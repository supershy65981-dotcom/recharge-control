from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from .constants import (
    IMPLEMENTATION_ROOT,
    NODE_RUNTIME,
    PYTHON_RUNTIME,
    ROOT,
    SUPER_STORE_SHA256,
)
from .contracts_runtime import (
    ContractError,
    blocked_contracts,
    p0_scenario_blockers,
    validate_final_state_fixture,
    validate_reservation_decision_declaration,
    validate_synthetic_fixture,
)
from .discovery import GroupInventory, inventory, inventory_summary, load_json, load_targets
from .guards import (
    BoundaryViolation,
    Finding,
    iter_files_without_links,
    normalize_relative,
    scan_declared_files,
    sha256_file,
    summarize_findings,
)
from .migrations import MigrationRehearsal, rehearse_sqlite_pair


EXIT_OK = 0
EXIT_PENDING = 2
EXIT_BLOCKED = 3
PROCESS_TIMEOUT_SECONDS = 180
INTERMEDIATE_DECISION = "DEFERRED_UNTIL_STABLE_OWNER_DELIVERIES"
HTTP_CORE_CANDIDATE_ROOT = (
    IMPLEMENTATION_ROOT / "07-hk-integration" / "candidate"
)
HTTP_CORE_CONTROL_ROOT_FILES = (
    "balance_provider.py",
    "business_v2_console.html",
    "business_v2_control.py",
    "card_pool_domain.py",
)
HTTP_CORE_FORBIDDEN_NAMES = frozenset(
    {
        "app.py",
        "exchange_rate_floor.py",
        "session_profile_adapter.py",
        "yika_api.py",
    }
)


@dataclass(frozen=True, slots=True)
class ProcessEvidence:
    name: str
    status: str
    return_code: int | None
    elapsed_ms: int
    output_sha256: str | None
    output_bytes: int
    detail: str
    test_count: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class HttpCoreArtifact:
    release_object: str
    source_root: Path
    relative_path: str
    role: str

    @property
    def source_path(self) -> Path:
        return self.source_root / Path(self.relative_path)


def _load_policy() -> Mapping[str, Any]:
    return load_json(ROOT / "config" / "policy.json")


def _runtime_status() -> dict[str, Any]:
    expected_python = PYTHON_RUNTIME.resolve(strict=False)
    actual_python = Path(sys.executable).resolve(strict=False)
    return {
        "python": {
            "expected": str(PYTHON_RUNTIME),
            "exists": PYTHON_RUNTIME.is_file(),
            "current_process_matches": actual_python == expected_python,
        },
        "node": {
            "expected": str(NODE_RUNTIME),
            "exists": NODE_RUNTIME.is_file(),
        },
    }


def _runtime_ready(*, require_node: bool) -> tuple[bool, dict[str, Any]]:
    status = _runtime_status()
    ready = bool(
        status["python"]["exists"]
        and status["python"]["current_process_matches"]
        and (status["node"]["exists"] or not require_node)
    )
    return ready, status


def _minimal_environment(
    *,
    python_paths: Sequence[Path] = (),
    offline: bool,
    loopback_only: bool = False,
) -> dict[str, str]:
    environment: dict[str, str] = {}
    for key in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT"):
        value = os.environ.get(key)
        if value:
            environment[key] = value
    environment.update(
        {
            "PATH": os.pathsep.join(
                [str(PYTHON_RUNTIME.parent), str(NODE_RUNTIME.parent)]
            ),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "ACCEPTANCE_OFFLINE": "1" if offline else "0",
            "ACCEPTANCE_LOOPBACK_ONLY": "1" if loopback_only else "0",
            "ACCEPTANCE_WORK_ROOT": str(ROOT / ".work"),
            "TEMP": str(ROOT / ".work"),
            "TMP": str(ROOT / ".work"),
            "NO_PROXY": "*",
            "no_proxy": "*",
        }
    )
    ordered_paths = [ROOT, *python_paths]
    environment["PYTHONPATH"] = os.pathsep.join(
        str(path.resolve(strict=True)) for path in ordered_paths
    )
    return environment


def _invoke_fixed(
    name: str,
    command: Sequence[str],
    *,
    python_paths: Sequence[Path] = (),
    timeout_seconds: int = PROCESS_TIMEOUT_SECONDS,
    loopback_only: bool = False,
) -> ProcessEvidence:
    allowed_executables = {
        str(PYTHON_RUNTIME.resolve(strict=True)),
        str(NODE_RUNTIME.resolve(strict=True)),
    }
    executable = str(Path(command[0]).resolve(strict=True))
    if executable not in allowed_executables:
        return ProcessEvidence(
            name,
            "BLOCKED",
            None,
            0,
            None,
            0,
            "executable is not an approved absolute runtime",
        )
    started = time.monotonic()
    try:
        completed = subprocess.run(
            list(command),
            cwd=ROOT,
            env=_minimal_environment(
                python_paths=python_paths,
                offline=True,
                loopback_only=loopback_only,
            ),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
            timeout=timeout_seconds,
        )
        output = completed.stdout or b""
        elapsed = int((time.monotonic() - started) * 1000)
        status = "PASS" if completed.returncode == 0 else "FAIL"
        count_match = re.search(rb"\bRan\s+(\d+)\s+tests?\b", output)
        return ProcessEvidence(
            name,
            status,
            completed.returncode,
            elapsed,
            hashlib.sha256(output).hexdigest().upper(),
            len(output),
            "captured output is represented by length and SHA-256 only",
            int(count_match.group(1)) if count_match else None,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return ProcessEvidence(
            name,
            "FAIL",
            None,
            int((time.monotonic() - started) * 1000),
            None,
            0,
            f"fixed process failed: {type(exc).__name__}",
        )


def _python_unittest(
    name: str,
    start_directory: Path,
    pattern: str,
    *,
    python_paths: Sequence[Path] = (),
    loopback_only: bool = False,
) -> ProcessEvidence:
    start_directory = start_directory.resolve(strict=True)
    command = [
        str(PYTHON_RUNTIME),
        "-B",
        "-m",
        "unittest",
        "discover",
        "-s",
        str(start_directory),
        "-p",
        pattern,
        "-v",
    ]
    return _invoke_fixed(
        name,
        command,
        python_paths=python_paths,
        loopback_only=loopback_only,
    )


def self_test() -> tuple[dict[str, Any], int]:
    ready, runtime = _runtime_ready(require_node=True)
    if not ready:
        return {
            "operation": "self-test",
            "status": "BLOCKED",
            "runtime": runtime,
            "processes": [],
        }, EXIT_BLOCKED
    processes = [
        _python_unittest(
            "06-framework-unittest",
            ROOT / "tests",
            "test_framework_*.py",
            python_paths=(ROOT,),
        ),
        _invoke_fixed(
            "06-python-offline-probe",
            [str(PYTHON_RUNTIME), "-B", str(ROOT / "tests" / "python_offline_probe.py")],
            python_paths=(ROOT,),
        ),
        _invoke_fixed(
            "06-python-loopback-only-probe",
            [
                str(PYTHON_RUNTIME),
                "-B",
                str(ROOT / "tests" / "python_loopback_probe.py"),
            ],
            python_paths=(ROOT,),
            loopback_only=True,
        ),
        _invoke_fixed(
            "06-node-offline-probe",
            [
                str(NODE_RUNTIME),
                "--require",
                str(ROOT / "acceptance" / "offline_node.cjs"),
                str(ROOT / "tests" / "node_offline_probe.cjs"),
            ],
        ),
    ]
    status = "PASS" if all(item.status == "PASS" for item in processes) else "FAIL"
    return {
        "operation": "self-test",
        "status": status,
        "runtime": runtime,
        "processes": [item.to_dict() for item in processes],
    }, EXIT_OK if status == "PASS" else EXIT_BLOCKED


def _contract_blockers() -> list[dict[str, str]]:
    snapshot = blocked_contracts()
    snapshot.extend(p0_scenario_blockers())
    corrected_01 = {
        "C01-01-TO-03-SUBMISSION",
        "CDK-ISSUE-001",
        "INT-01-03-001",
        "MIGRATE-001",
    }
    pending_03_04_supersede = {
        "C02-03-TO-04-RESERVATION",
        "ORDER-SKIP-001",
        "INT-03-04-001",
        "ORDER-SUPERSEDE-001",
        "ORDER-SUPERSEDED-REPLAY-001",
        "ORDER-SUPERSEDE-MANUAL-001",
        "ORDER-SUPERSEDE-RACE-001",
        "ORDER-REQUEUE-001",
        "ORDER-RETIRED-REPLAY-001",
        "ORDER-REQUEUE-REJECT-001",
        "ORDER-REQUEUE-RACE-001",
    }
    future_recovery = {
        "C03-04-TO-03-RECOVERY",
        "ORDER-RESTORE-001",
    }
    corrected_04 = {
        "CARD-RESERVE-001",
        "CARD-MOVE-001",
        "CARD-THRESHOLD-001",
        "CARD-COUNT-001",
        "CARD-RECOVER-001",
        "CARD-NOTIFY-001",
    }
    result: list[dict[str, str]] = []
    for item in snapshot:
        identifier = item["id"]
        if identifier in corrected_01:
            current = "corrected_01_delivery_detected_pending_stable_manifest_and_execution"
        elif identifier in pending_03_04_supersede:
            current = "awaiting_frozen_supersede_owner_delivery_and_stable_manifests"
        elif identifier in future_recovery:
            current = "awaiting_frozen_category_recovery_event_contract"
        elif identifier in corrected_04:
            current = "corrected_04_tests_detected_pending_stable_manifest_and_execution"
        elif identifier in {"C05-MIGRATION-SEQUENCE", "ROLLBACK-001"}:
            current = "awaiting_owner_rollback_or_forward_repair_material"
        elif identifier in {"C04-RESULT-FANOUT", "INT-RESULT-001"}:
            current = "awaiting_frozen_future_adapter_contract"
        else:
            current = "awaiting_corrected_delivery"
        result.append(
            {
                "id": identifier,
                "status": current,
                "snapshot_status": item["status"],
            }
        )
    freeze = load_json(ROOT / "config" / "interface-freeze.json")
    reservation = freeze.get("reservation_decision")
    if not isinstance(reservation, dict):
        result.append({"id": "ReservationDecision", "status": "blocked_missing_declaration"})
    else:
        try:
            validate_reservation_decision_declaration(reservation)
        except ContractError:
            result.append(
                {
                    "id": "ReservationDecision",
                    "status": str(reservation.get("status", "blocked_invalid_declaration")),
                }
            )
    cdk = freeze.get("cdk_alignment")
    if not isinstance(cdk, dict) or cdk.get("status") != "ready":
        result.append(
            {
                "id": "01-contract-schema-alignment",
                "status": str(
                    cdk.get("status", "blocked_missing_declaration")
                    if isinstance(cdk, dict)
                    else "blocked_missing_declaration"
                ),
            }
        )
    unique = {(item["id"], item["status"]): item for item in result}
    return list(unique.values())


def inventory_report() -> tuple[dict[str, Any], int]:
    ready, runtime = _runtime_ready(require_node=False)
    try:
        items = inventory()
        structural = inventory_summary(items)
        validate_synthetic_fixture()
        validate_final_state_fixture()
        blockers = _contract_blockers()
    except (OSError, ValueError, ContractError, BoundaryViolation) as exc:
        return {
            "operation": "inventory",
            "status": "BLOCKED",
            "runtime": runtime,
            "detail": f"inventory validation failed: {type(exc).__name__}",
        }, EXIT_BLOCKED
    status = structural["status"]
    if blockers and status != "BLOCKED":
        status = "PENDING"
    if not ready:
        status = "BLOCKED"
    return {
        "operation": "inventory",
        "status": status,
        "runtime": runtime,
        "structural": structural,
        "contract_blockers": blockers,
        "business_suites_executed": False,
    }, EXIT_OK if status == "READY" else EXIT_PENDING if status == "PENDING" else EXIT_BLOCKED


def _wire_source_hashes() -> dict[str, str]:
    group_03 = (IMPLEMENTATION_ROOT / "03-order-queue").resolve(strict=True)
    group_04 = (IMPLEMENTATION_ROOT / "04-card-pools").resolve(strict=True)
    roots = (group_03, group_04)
    files = {
        "03/API_CONTRACT.md": group_03 / "API_CONTRACT.md",
        "03/order_queue.py": group_03 / "order_queue.py",
        "04/card_pool_domain.py": group_04 / "card_pool_domain.py",
        "04/contracts/INTERFACE_CONTRACTS.md": group_04
        / "contracts"
        / "INTERFACE_CONTRACTS.md",
        "04/migrations/001_card_pool_domain.sql": group_04
        / "migrations"
        / "001_card_pool_domain.sql",
        "04/tests/test_resource_adapter.py": group_04
        / "tests"
        / "test_resource_adapter.py",
    }
    return {name: sha256_file(path, roots) for name, path in files.items()}


def wire_contract_test() -> tuple[dict[str, Any], int]:
    """Run only the architecture-authorized 03/04 JSON wire contract suite."""

    ready, runtime = _runtime_ready(require_node=False)
    if not ready:
        return {
            "operation": "wire-test",
            "status": "BLOCKED",
            "release_decision": INTERMEDIATE_DECISION,
            "final_global_decision": False,
            "runtime": runtime,
            "business_suites_executed": False,
        }, EXIT_BLOCKED
    try:
        freeze = load_json(ROOT / "config" / "interface-freeze.json")
        validate_reservation_decision_declaration(freeze["reservation_decision"])
        before = _wire_source_hashes()
    except (OSError, KeyError, ContractError, BoundaryViolation) as exc:
        return {
            "operation": "wire-test",
            "status": "BLOCKED",
            "release_decision": INTERMEDIATE_DECISION,
            "final_global_decision": False,
            "detail": f"wire preflight failed: {type(exc).__name__}",
            "business_suites_executed": False,
        }, EXIT_BLOCKED

    process = _python_unittest(
        "03-04-json-wire-contract",
        ROOT / "suites",
        "test_reservation_wire_bridge.py",
        python_paths=(
            IMPLEMENTATION_ROOT / "03-order-queue",
            IMPLEMENTATION_ROOT / "04-card-pools",
        ),
    )
    try:
        after = _wire_source_hashes()
        stable = before == after
    except (OSError, BoundaryViolation):
        after = {}
        stable = False
    status = "PASS" if process.status == "PASS" and stable else "FAIL"
    return {
        "operation": "wire-test",
        "snapshot_type": "INTERMEDIATE_ACTIVE_OWNER_BUILDS",
        "scope": "03_04_json_wire_synthetic_only",
        "status": status,
        "release_decision": INTERMEDIATE_DECISION,
        "final_global_decision": False,
        "runtime": runtime,
        "wire_schema": "reservation-decision-json-wire-v1",
        "wire_schema_sha256": sha256_file(
            ROOT / "schemas" / "reservation-decision-wire.schema.json", (ROOT,)
        ),
        "local_python_type_identity_required": False,
        "source_hashes_before": before,
        "source_hashes_after": after,
        "source_snapshot_stable": stable,
        "process": process.to_dict(),
        "business_suites_executed": True,
        "production_actions_executed": False,
        "global_acceptance_unlocked": False,
    }, EXIT_OK if status == "PASS" else EXIT_BLOCKED


def _manifest_for(item: GroupInventory) -> Mapping[str, Any]:
    path = Path(item.root) / "delivery-manifest.json"
    return load_json(path)


def _scan_and_hash(
    items: Sequence[GroupInventory],
    policy: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    findings: list[Finding] = []
    hashes: list[dict[str, Any]] = []
    approved_roots = [Path(item.root).resolve(strict=True) for item in items]
    for item in items:
        manifest = _manifest_for(item)
        artifacts = manifest.get("artifacts", [])
        declared: list[tuple[str, str]] = []
        declared_names: set[str] = set()
        for artifact in artifacts:
            relative = normalize_relative(artifact["path"])
            role = str(artifact["role"])
            declared.append((relative, role))
            declared_names.add(relative)
            path = Path(item.root) / Path(relative)
            try:
                actual = sha256_file(path, approved_roots)
            except (OSError, BoundaryViolation):
                findings.append(Finding("HASH-READ-BLOCKED", relative))
                continue
            expected = str(artifact["sha256"]).upper()
            hashes.append(
                {
                    "group": item.group,
                    "path": relative,
                    "matches": actual == expected,
                    "sha256": actual,
                }
            )
            if actual != expected:
                findings.append(Finding("HASH-MISMATCH", relative))
        findings.extend(
            scan_declared_files(
                Path(item.root),
                declared,
                policy,
                chrome1_profile=item.group == "05",
            )
        )
        if item.group == "05":
            all_files, link_findings = iter_files_without_links(Path(item.root))
            findings.extend(link_findings)
            for path in all_files:
                relative = path.relative_to(Path(item.root)).as_posix()
                if relative != "delivery-manifest.json" and relative not in declared_names:
                    findings.append(Finding("CHROME1-UNDECLARED-FILE", relative))
    return summarize_findings(findings), hashes


def _run_delivery_suites(
    staged_roots: Mapping[str, Path], targets: Mapping[str, Any]
) -> list[ProcessEvidence]:
    results: list[ProcessEvidence] = []
    for group in ("01", "03", "04"):
        target = targets["groups"][group]
        suite = target.get("test_suite")
        if not isinstance(suite, dict):
            continue
        root = staged_roots[group]
        results.append(
            _python_unittest(
                f"group-{group}-synthetic-tests",
                root / normalize_relative(suite["directory"]),
                str(suite["pattern"]),
                python_paths=(root,),
            )
        )
    results.append(
        _python_unittest(
            "06-cross-group-contract-tests",
            ROOT / "suites",
            "test_*.py",
            python_paths=(
                staged_roots["01"],
                staged_roots["03"],
                staged_roots["04"],
            ),
        )
    )
    return results


def _stage_owner_delivery(item: GroupInventory, stage_root: Path) -> Path:
    """Copy one hash-declared owner delivery into a 06-local stage."""

    stage_root = stage_root.resolve(strict=True)
    stage_root.relative_to((ROOT / ".work").resolve(strict=True))
    owner_root = Path(item.root).resolve(strict=True)
    destination_root = stage_root / item.group
    destination_root.mkdir()
    manifest = _manifest_for(item)
    for artifact in manifest.get("artifacts", []):
        relative = normalize_relative(artifact["path"])
        source = owner_root / Path(relative)
        expected = str(artifact["sha256"]).upper()
        if sha256_file(source, (owner_root,)) != expected:
            raise BoundaryViolation("owner artifact changed before staging")
        destination = destination_root / Path(relative)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        if sha256_file(destination, (destination_root,)) != expected:
            raise BoundaryViolation("staged artifact hash differs from owner manifest")
    return destination_root


def _stage_delivery_roots(
    items: Sequence[GroupInventory], stage_root: Path
) -> dict[str, Path]:
    """Copy hash-declared executable deliveries into the 06-local work area."""

    stage_root = stage_root.resolve(strict=True)
    stage_root.relative_to((ROOT / ".work").resolve(strict=True))
    staged: dict[str, Path] = {}
    for item in items:
        if item.group not in {"01", "03", "04"}:
            continue
        staged[item.group] = _stage_owner_delivery(item, stage_root)
    if set(staged) != {"01", "03", "04"}:
        raise BoundaryViolation("all executable owner deliveries must be staged")
    return staged


def _run_owner_migration_probe(group: str, staged_root: Path) -> ProcessEvidence:
    return _invoke_fixed(
        f"group-{group}-migration-forward-repair",
        [
            str(PYTHON_RUNTIME),
            "-B",
            str(ROOT / "suites" / "owner_migration_probe.py"),
            "--group",
            group,
            "--root",
            str(staged_root),
        ],
        python_paths=(staged_root,),
    )


def owner_accept(group: str) -> tuple[dict[str, Any], int]:
    """Formally validate one stable owner without unlocking global acceptance."""

    if group not in {"01", "03", "04"}:
        raise ValueError("owner-accept group must be 01, 03, or 04")
    ready, runtime = _runtime_ready(require_node=True)
    policy = _load_policy()
    targets = load_targets()
    try:
        items = inventory(targets)
        item = next(candidate for candidate in items if candidate.group == group)
    except (OSError, ValueError, StopIteration, ContractError, BoundaryViolation) as exc:
        return {
            "operation": "owner-accept",
            "group": group,
            "status": "BLOCKED",
            "release_decision": "NOT_A_RELEASE_AUTHORIZATION",
            "runtime": runtime,
            "detail": f"owner preflight failed: {type(exc).__name__}",
            "business_suites_executed": False,
        }, EXIT_BLOCKED
    if not ready or item.status != "READY":
        status = "BLOCKED" if item.status == "BLOCKED" or not ready else "PENDING"
        return {
            "operation": "owner-accept",
            "group": group,
            "status": status,
            "release_decision": "NOT_A_RELEASE_AUTHORIZATION",
            "runtime": runtime,
            "inventory": item.to_dict(),
            "business_suites_executed": False,
            "rule": "an owner suite runs only from a structurally READY manifest",
        }, EXIT_BLOCKED if status == "BLOCKED" else EXIT_PENDING

    findings, hashes = _scan_and_hash([item], policy)
    if findings:
        return {
            "operation": "owner-accept",
            "group": group,
            "status": "BLOCKED",
            "release_decision": "NOT_A_RELEASE_AUTHORIZATION",
            "boundary_findings": findings,
            "artifact_hashes": hashes,
            "business_suites_executed": False,
        }, EXIT_BLOCKED

    framework, framework_code = self_test()
    if framework_code != EXIT_OK:
        return {
            "operation": "owner-accept",
            "group": group,
            "status": "FAIL",
            "release_decision": "NOT_A_RELEASE_AUTHORIZATION",
            "framework": framework,
            "business_suites_executed": False,
        }, EXIT_BLOCKED

    target = targets["groups"][group]
    suite = target.get("test_suite")
    if not isinstance(suite, dict):
        raise ValueError("owner target has no test suite")
    try:
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as stage_value:
            staged_root = _stage_owner_delivery(item, Path(stage_value))
            processes = [
                _python_unittest(
                    f"group-{group}-synthetic-tests",
                    staged_root / normalize_relative(suite["directory"]),
                    str(suite["pattern"]),
                    python_paths=(staged_root,),
                ),
                _run_owner_migration_probe(group, staged_root),
            ]
    except (OSError, ValueError, KeyError, BoundaryViolation) as exc:
        return {
            "operation": "owner-accept",
            "group": group,
            "status": "BLOCKED",
            "release_decision": "NOT_A_RELEASE_AUTHORIZATION",
            "detail": f"isolated owner staging failed: {type(exc).__name__}",
            "business_suites_executed": False,
        }, EXIT_BLOCKED

    post_findings, post_hashes = _scan_and_hash([item], policy)
    source_snapshot_stable = not post_findings and hashes == post_hashes
    process_pass = all(process.status == "PASS" for process in processes)
    status = "PASS" if process_pass and source_snapshot_stable else "FAIL"
    manifest = _manifest_for(item)
    forward_repair_material = any(
        artifact.get("role") == "migration_down_or_forward_repair"
        for artifact in manifest.get("artifacts", [])
        if isinstance(artifact, dict)
    )
    if not forward_repair_material:
        status = "FAIL"
    return {
        "operation": "owner-accept",
        "group": group,
        "status": status,
        "technical_conclusion": "OWNER_READY" if status == "PASS" else "OWNER_NOT_READY",
        "release_decision": "NOT_A_RELEASE_AUTHORIZATION",
        "runtime": runtime,
        "inventory": item.to_dict(),
        "artifact_hashes": hashes,
        "source_snapshot_stable": source_snapshot_stable,
        "forward_repair_material_declared": forward_repair_material,
        "framework": framework,
        "processes": [process.to_dict() for process in processes],
        "business_suites_executed": True,
        "production_actions_executed": False,
        "assembly_scope_included": False,
    }, EXIT_OK if status == "PASS" else EXIT_BLOCKED


def _http_core_excluded(relative: Path) -> bool:
    lowered_parts = tuple(part.casefold() for part in relative.parts)
    if any(part in {"__pycache__", ".pytest_cache"} for part in lowered_parts):
        return True
    if relative.suffix.casefold() == ".pyc":
        return True
    if relative.name.casefold() in HTTP_CORE_FORBIDDEN_NAMES:
        return True
    return any("worker" in part or "yika" in part for part in lowered_parts)


def _http_core_role(relative: Path) -> str:
    lowered = tuple(part.casefold() for part in relative.parts)
    if "tests" in lowered:
        return "synthetic_test"
    if "migrations" in lowered or relative.suffix.casefold() == ".sql":
        return "migration_up"
    if "docs" in lowered or relative.suffix.casefold() == ".md":
        return "contract"
    return "source"


def _select_http_core_artifacts() -> tuple[list[HttpCoreArtifact], list[str]]:
    candidate_root = HTTP_CORE_CANDIDATE_ROOT.resolve(strict=True)
    app_root = (candidate_root / "recharge-app").resolve(strict=True)
    app_business_root = (app_root / "business_v2").resolve(strict=True)
    control_root = (candidate_root / "recharge-control").resolve(strict=True)
    artifacts: list[HttpCoreArtifact] = []
    excluded: list[str] = []

    app_files, app_links = iter_files_without_links(app_business_root)
    if app_links:
        raise BoundaryViolation("07 recharge-app whitelist contains a reparse point")
    for source in app_files:
        relative = source.relative_to(app_root)
        if _http_core_excluded(relative):
            excluded.append(f"recharge-app/{relative.as_posix()}")
            continue
        artifacts.append(
            HttpCoreArtifact(
                "recharge-app",
                app_root,
                relative.as_posix(),
                _http_core_role(relative),
            )
        )

    for relative_value in HTTP_CORE_CONTROL_ROOT_FILES:
        source = control_root / relative_value
        if not source.is_file():
            raise BoundaryViolation("07 recharge-control whitelist file is missing")
        relative = Path(relative_value)
        artifacts.append(
            HttpCoreArtifact(
                "recharge-control",
                control_root,
                relative.as_posix(),
                _http_core_role(relative),
            )
        )
    for directory_name in ("migrations", "tests"):
        directory = (control_root / directory_name).resolve(strict=True)
        files, links = iter_files_without_links(directory)
        if links:
            raise BoundaryViolation(
                "07 recharge-control whitelist contains a reparse point"
            )
        for source in files:
            relative = source.relative_to(control_root)
            if _http_core_excluded(relative):
                excluded.append(f"recharge-control/{relative.as_posix()}")
                continue
            artifacts.append(
                HttpCoreArtifact(
                    "recharge-control",
                    control_root,
                    relative.as_posix(),
                    _http_core_role(relative),
                )
            )

    required = {
        ("recharge-app", "business_v2/tests/test_http_contract.py"),
        ("recharge-app", "business_v2/tests/test_service_queue.py"),
        ("recharge-control", "balance_provider.py"),
        ("recharge-control", "business_v2_console.html"),
        ("recharge-control", "business_v2_control.py"),
        ("recharge-control", "card_pool_domain.py"),
        ("recharge-control", "tests/test_business_v2_control.py"),
        ("recharge-control", "tests/test_nonpayment_integration.py"),
    }
    selected = {(item.release_object, item.relative_path) for item in artifacts}
    if not required.issubset(selected):
        raise BoundaryViolation("07 HTTP-core required whitelist evidence is missing")
    if len(selected) != len(artifacts):
        raise BoundaryViolation("07 HTTP-core whitelist contains duplicate paths")
    artifacts.sort(key=lambda item: (item.release_object, item.relative_path))
    return artifacts, sorted(excluded)


def _http_core_policy(policy: Mapping[str, Any]) -> dict[str, Any]:
    scoped = dict(policy)
    execution = dict(policy.get("execution_system", {}))
    execution["forbidden_code_patterns"] = [
        r"(?i)^\s*(?:from|import)\s+[^\r\n]*(?:legacy|old)[_-]?worker\b",
        r"(?i)\b(?:legacy|old)[_-]?worker\s*\(",
        r"(?i)\bremote[_-]?(?:dispatch|worker)\s*\(",
        r"(?i)\b(?:requests|httpx|aiohttp)\.(?:get|post|put|patch|delete|request)\s*\(",
    ]
    scoped["execution_system"] = execution
    return scoped


def _scan_http_core_artifacts(
    artifacts: Sequence[HttpCoreArtifact], policy: Mapping[str, Any]
) -> list[dict[str, Any]]:
    findings: list[Finding] = []
    scoped_policy = _http_core_policy(policy)
    roots = sorted({item.source_root for item in artifacts}, key=str)
    for root in roots:
        declared = [
            (item.relative_path, item.role)
            for item in artifacts
            if item.source_root == root
        ]
        findings.extend(scan_declared_files(root, declared, scoped_policy))
    return summarize_findings(findings)


def _hash_http_core_artifacts(
    artifacts: Sequence[HttpCoreArtifact],
) -> list[dict[str, Any]]:
    return [
        {
            "release_object": item.release_object,
            "path": item.relative_path,
            "sha256": sha256_file(item.source_path, (item.source_root,)),
        }
        for item in artifacts
    ]


def _stage_http_core_artifacts(
    artifacts: Sequence[HttpCoreArtifact],
    hashes: Sequence[Mapping[str, Any]],
    stage_root: Path,
) -> dict[str, Path]:
    stage_root = stage_root.resolve(strict=True)
    stage_root.relative_to((ROOT / ".work").resolve(strict=True))
    expected = {
        (str(item["release_object"]), str(item["path"])): str(item["sha256"])
        for item in hashes
    }
    staged_roots: dict[str, Path] = {}
    for release_object in ("recharge-app", "recharge-control"):
        destination_root = stage_root / release_object
        destination_root.mkdir()
        staged_roots[release_object] = destination_root
    for item in artifacts:
        key = (item.release_object, item.relative_path)
        digest = sha256_file(item.source_path, (item.source_root,))
        if digest != expected.get(key):
            raise BoundaryViolation("07 source changed before whitelist staging")
        destination = staged_roots[item.release_object] / Path(item.relative_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(item.source_path, destination)
        if sha256_file(destination, (staged_roots[item.release_object],)) != digest:
            raise BoundaryViolation("07 staged whitelist hash differs from source")
    return staged_roots


def http_core_technical() -> tuple[dict[str, Any], int]:
    """Validate the authorized 07 HTTP core without claiming assembly readiness."""

    ready, runtime = _runtime_ready(require_node=True)
    if not ready:
        return {
            "operation": "http-core-technical",
            "gate": "07_HTTP_CORE_TECHNICAL",
            "status": "BLOCKED",
            "release_decision": "NOT_A_RELEASE_AUTHORIZATION",
            "runtime": runtime,
            "business_suites_executed": False,
        }, EXIT_BLOCKED
    policy = _load_policy()
    try:
        artifacts, excluded = _select_http_core_artifacts()
        before = _hash_http_core_artifacts(artifacts)
        boundary_findings = _scan_http_core_artifacts(artifacts, policy)
    except (OSError, ValueError, KeyError, BoundaryViolation) as exc:
        return {
            "operation": "http-core-technical",
            "gate": "07_HTTP_CORE_TECHNICAL",
            "status": "BLOCKED",
            "release_decision": "NOT_A_RELEASE_AUTHORIZATION",
            "detail": f"07 whitelist preflight failed: {type(exc).__name__}",
            "business_suites_executed": False,
        }, EXIT_BLOCKED
    if boundary_findings:
        return {
            "operation": "http-core-technical",
            "gate": "07_HTTP_CORE_TECHNICAL",
            "status": "BLOCKED",
            "release_decision": "NOT_A_RELEASE_AUTHORIZATION",
            "boundary_findings": boundary_findings,
            "source_hashes": before,
            "business_suites_executed": False,
        }, EXIT_BLOCKED

    framework, framework_code = self_test()
    if framework_code != EXIT_OK:
        return {
            "operation": "http-core-technical",
            "gate": "07_HTTP_CORE_TECHNICAL",
            "status": "FAIL",
            "release_decision": "NOT_A_RELEASE_AUTHORIZATION",
            "framework": framework,
            "business_suites_executed": False,
        }, EXIT_BLOCKED
    try:
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as stage_value:
            staged = _stage_http_core_artifacts(artifacts, before, Path(stage_value))
            app_tests = staged["recharge-app"] / "business_v2" / "tests"
            control_tests = staged["recharge-control"] / "tests"
            processes = [
                _python_unittest(
                    "07-recharge-app-domain-queue",
                    app_tests,
                    "test_service_queue.py",
                    python_paths=(staged["recharge-app"],),
                ),
                _python_unittest(
                    "07-recharge-app-strict-json-loopback-http",
                    app_tests,
                    "test_http_contract.py",
                    python_paths=(staged["recharge-app"],),
                    loopback_only=True,
                ),
                _python_unittest(
                    "07-recharge-control-http-provider",
                    control_tests,
                    "test_*.py",
                    python_paths=(staged["recharge-control"],),
                ),
            ]
    except (OSError, ValueError, KeyError, BoundaryViolation) as exc:
        return {
            "operation": "http-core-technical",
            "gate": "07_HTTP_CORE_TECHNICAL",
            "status": "BLOCKED",
            "release_decision": "NOT_A_RELEASE_AUTHORIZATION",
            "detail": f"07 isolated staging failed: {type(exc).__name__}",
            "business_suites_executed": False,
        }, EXIT_BLOCKED

    after = _hash_http_core_artifacts(artifacts)
    source_snapshot_stable = before == after
    process_pass = all(item.status == "PASS" for item in processes)
    status = "PASS" if process_pass and source_snapshot_stable else "FAIL"
    return {
        "operation": "http-core-technical",
        "gate": "07_HTTP_CORE_TECHNICAL",
        "status": status,
        "technical_conclusion": (
            "HTTP_CORE_READY" if status == "PASS" else "HTTP_CORE_NOT_READY"
        ),
        "release_assembly_gate": "07_RELEASE_ASSEMBLY",
        "release_assembly_status": "PENDING",
        "release_decision": "NOT_A_RELEASE_AUTHORIZATION",
        "runtime": runtime,
        "framework": framework,
        "whitelist_file_count": len(artifacts),
        "source_hashes": before,
        "source_snapshot_stable": source_snapshot_stable,
        "boundary_findings": [],
        "excluded_source_entries": excluded,
        "excluded_by_rule": [
            "cache and bytecode",
            "app.py and session_profile_adapter.py",
            "worker-related paths",
            "yika_api.py and old YIKA paths",
            "exchange_rate_floor.py",
        ],
        "network_mode": "numeric_loopback_only_for_standard_library_http_test",
        "processes": [item.to_dict() for item in processes],
        "business_suites_executed": True,
        "synthetic_sqlite_only": True,
        "strict_json_tested": True,
        "browser_visual_test_executed": False,
        "external_interfaces_called": False,
        "production_services_started": False,
        "production_actions_executed": False,
        "super_store_expected_sha256": SUPER_STORE_SHA256,
        "super_store_read_or_tested": False,
        "payment_implementation_read_or_tested": False,
        "assembly_manifest_used": False,
    }, EXIT_OK if status == "PASS" else EXIT_BLOCKED


def staged_wire_contract_test() -> tuple[dict[str, Any], int]:
    """Run the frozen 03/04 JSON bridge only from manifest-staged owners."""

    ready, runtime = _runtime_ready(require_node=False)
    policy = _load_policy()
    targets = load_targets()
    try:
        selected = [item for item in inventory(targets) if item.group in {"03", "04"}]
    except (OSError, ValueError, ContractError, BoundaryViolation) as exc:
        return {
            "operation": "staged-wire-test",
            "status": "BLOCKED",
            "release_decision": "NOT_A_RELEASE_AUTHORIZATION",
            "runtime": runtime,
            "detail": f"staged wire preflight failed: {type(exc).__name__}",
            "business_suites_executed": False,
        }, EXIT_BLOCKED
    states = {item.group: item.status for item in selected}
    if not ready or states != {"03": "READY", "04": "READY"}:
        status = "BLOCKED" if not ready or "BLOCKED" in states.values() else "PENDING"
        return {
            "operation": "staged-wire-test",
            "status": status,
            "release_decision": "NOT_A_RELEASE_AUTHORIZATION",
            "runtime": runtime,
            "owners": [item.to_dict() for item in selected],
            "business_suites_executed": False,
            "rule": "both 03 and 04 manifests must be structurally READY",
        }, EXIT_BLOCKED if status == "BLOCKED" else EXIT_PENDING

    findings, hashes = _scan_and_hash(selected, policy)
    if findings:
        return {
            "operation": "staged-wire-test",
            "status": "BLOCKED",
            "release_decision": "NOT_A_RELEASE_AUTHORIZATION",
            "boundary_findings": findings,
            "artifact_hashes": hashes,
            "business_suites_executed": False,
        }, EXIT_BLOCKED

    try:
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as stage_value:
            stage_root = Path(stage_value)
            staged = {
                item.group: _stage_owner_delivery(item, stage_root) for item in selected
            }
            process = _python_unittest(
                "03-04-staged-json-wire-contract",
                ROOT / "suites",
                "test_reservation_wire_bridge.py",
                python_paths=(staged["03"], staged["04"]),
            )
    except (OSError, ValueError, KeyError, BoundaryViolation) as exc:
        return {
            "operation": "staged-wire-test",
            "status": "BLOCKED",
            "release_decision": "NOT_A_RELEASE_AUTHORIZATION",
            "detail": f"staged wire execution failed: {type(exc).__name__}",
            "business_suites_executed": False,
        }, EXIT_BLOCKED

    post_findings, post_hashes = _scan_and_hash(selected, policy)
    source_snapshot_stable = not post_findings and hashes == post_hashes
    status = "PASS" if process.status == "PASS" and source_snapshot_stable else "FAIL"
    return {
        "operation": "staged-wire-test",
        "status": status,
        "technical_conclusion": "WIRE_READY" if status == "PASS" else "WIRE_NOT_READY",
        "release_decision": "NOT_A_RELEASE_AUTHORIZATION",
        "runtime": runtime,
        "owners": [item.to_dict() for item in selected],
        "artifact_hashes": hashes,
        "source_snapshot_stable": source_snapshot_stable,
        "process": process.to_dict(),
        "wire_schema": "reservation-decision-json-wire-v1",
        "local_python_type_identity_required": False,
        "business_suites_executed": True,
        "production_actions_executed": False,
        "assembly_scope_included": False,
    }, EXIT_OK if status == "PASS" else EXIT_BLOCKED


def _migration_rehearsals(
    items: Sequence[GroupInventory],
    staged_roots: Mapping[str, Path],
) -> list[MigrationRehearsal]:
    results: list[MigrationRehearsal] = []
    roots = list(staged_roots.values())
    for item in items:
        if item.group not in {"01", "03", "04"}:
            continue
        root = staged_roots[item.group]
        manifest = _manifest_for(item)
        artifacts = manifest.get("artifacts", [])
        ups = [artifact for artifact in artifacts if artifact.get("role") == "migration_up"]
        recovery = [
            artifact
            for artifact in artifacts
            if artifact.get("role") == "migration_down_or_forward_repair"
        ]
        sql_ups = [artifact for artifact in ups if str(artifact.get("path", "")).endswith(".sql")]
        sql_downs = [
            artifact
            for artifact in recovery
            if str(artifact.get("path", "")).endswith(".sql")
        ]
        if len(sql_ups) != 1 or len(sql_downs) != 1:
            results.append(
                MigrationRehearsal(
                    f"group-{item.group}",
                    "PENDING",
                    None,
                    None,
                    None,
                    "one owner-declared SQLite up and recovery SQL pair is required",
                )
            )
            continue
        results.append(
            rehearse_sqlite_pair(
                f"group-{item.group}",
                root / normalize_relative(sql_ups[0]["path"]),
                root / normalize_relative(sql_downs[0]["path"]),
                approved_roots=roots,
            )
        )
    return results


def _release_gates(policy: Mapping[str, Any]) -> list[dict[str, Any]]:
    payment = load_json(ROOT / "evidence" / "payment-baseline.json")
    expected = SUPER_STORE_SHA256
    return [
        {
            "id": "RG-06",
            "status": "PASS"
            if payment.get("super_store_sha256") == expected
            and payment.get("super_store_source_baseline_closed") is True
            else "PENDING",
            "verification": "redacted owner attestation only",
        },
        {
            "id": "RG-07",
            "status": "PASS"
            if payment.get("payment_mode_enabled") is True
            and payment.get("alipay_monitor_enabled") is True
            and payment.get("first_real_e2e_signed_off") is True
            else "PENDING",
            "verification": "redacted owner attestation only",
        },
        {
            "id": "RG-13",
            "status": "PASS"
            if policy.get("current_release_authorization")
            else "PENDING",
            "verification": "architecture-window written authorization",
        },
    ]


def accept() -> tuple[dict[str, Any], int]:
    ready, runtime = _runtime_ready(require_node=True)
    policy = _load_policy()
    targets = load_targets()
    try:
        items = inventory(targets)
        structural = inventory_summary(items)
        blockers = _contract_blockers()
    except (OSError, ValueError, ContractError, BoundaryViolation) as exc:
        return {
            "operation": "accept",
            "status": "BLOCKED",
            "release_decision": "NO-GO",
            "runtime": runtime,
            "detail": f"preflight failed: {type(exc).__name__}",
            "business_suites_executed": False,
        }, EXIT_BLOCKED
    if not ready:
        return {
            "operation": "accept",
            "status": "BLOCKED",
            "release_decision": "NO-GO",
            "runtime": runtime,
            "business_suites_executed": False,
        }, EXIT_BLOCKED
    if structural["status"] != "READY" or blockers:
        status = "BLOCKED" if structural["status"] == "BLOCKED" else "PENDING"
        return {
            "operation": "accept",
            "status": status,
            "release_decision": "NO-GO",
            "runtime": runtime,
            "structural": structural,
            "contract_blockers": blockers,
            "release_gates": _release_gates(policy),
            "business_suites_executed": False,
            "rule": "no partial business-suite execution",
        }, EXIT_BLOCKED if status == "BLOCKED" else EXIT_PENDING

    findings, hashes = _scan_and_hash(items, policy)
    if findings:
        return {
            "operation": "accept",
            "status": "BLOCKED",
            "release_decision": "NO-GO",
            "boundary_findings": findings,
            "artifact_hashes": hashes,
            "business_suites_executed": False,
        }, EXIT_BLOCKED

    framework, framework_code = self_test()
    if framework_code != EXIT_OK:
        return {
            "operation": "accept",
            "status": "FAIL",
            "release_decision": "NO-GO",
            "framework": framework,
            "business_suites_executed": False,
        }, EXIT_BLOCKED

    try:
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as stage_value:
            staged_roots = _stage_delivery_roots(items, Path(stage_value))
            processes = _run_delivery_suites(staged_roots, targets)
            rehearsals = _migration_rehearsals(items, staged_roots)
    except (OSError, ValueError, KeyError, BoundaryViolation) as exc:
        return {
            "operation": "accept",
            "status": "BLOCKED",
            "release_decision": "NO-GO",
            "detail": f"isolated staging failed: {type(exc).__name__}",
            "business_suites_executed": False,
        }, EXIT_BLOCKED

    post_findings, post_hashes = _scan_and_hash(items, policy)
    source_snapshot_stable = not post_findings and hashes == post_hashes
    if not source_snapshot_stable:
        return {
            "operation": "accept",
            "status": "FAIL",
            "release_decision": "NO-GO",
            "boundary_findings": post_findings,
            "artifact_hashes_before": hashes,
            "artifact_hashes_after": post_hashes,
            "source_snapshot_stable": False,
            "business_suites_executed": True,
        }, EXIT_BLOCKED
    process_pass = all(item.status == "PASS" for item in processes)
    migration_pass = all(item.status == "PASS" for item in rehearsals)
    technical_status = "PASS" if process_pass and migration_pass else "FAIL" if not process_pass else "PENDING"
    release_gates = _release_gates(policy)
    release_decision = (
        "ELIGIBLE_FOR_ARCHITECTURE_REVIEW"
        if technical_status == "PASS"
        and all(gate["status"] == "PASS" for gate in release_gates)
        else "NO-GO"
    )
    return {
        "operation": "accept",
        "status": technical_status,
        "release_decision": release_decision,
        "runtime": runtime,
        "artifact_hashes": hashes,
        "source_snapshot_stable": source_snapshot_stable,
        "framework": framework,
        "processes": [item.to_dict() for item in processes],
        "migration_rehearsals": [item.to_dict() for item in rehearsals],
        "release_gates": release_gates,
        "business_suites_executed": True,
        "production_actions_executed": False,
    }, EXIT_OK if technical_status == "PASS" else EXIT_PENDING if technical_status == "PENDING" else EXIT_BLOCKED


def watch(max_cycles: int, interval_seconds: int) -> tuple[dict[str, Any], int]:
    if max_cycles < 1 or max_cycles > 1000:
        raise ValueError("max_cycles must be between 1 and 1000")
    if interval_seconds < 1 or interval_seconds > 60:
        raise ValueError("interval_seconds must be between 1 and 60")
    history: list[dict[str, Any]] = []
    final_code = EXIT_PENDING
    for cycle in range(1, max_cycles + 1):
        report, final_code = accept()
        history.append(
            {
                "cycle": cycle,
                "status": report["status"],
                "release_decision": report.get("release_decision", "NO-GO"),
            }
        )
        if report["status"] not in {"PENDING"}:
            return {
                "operation": "watch",
                "status": report["status"],
                "cycles": history,
                "final": report,
            }, final_code
        if cycle < max_cycles:
            time.sleep(interval_seconds)
    return {
        "operation": "watch",
        "status": "PENDING",
        "cycles": history,
        "final": report,
    }, EXIT_PENDING
