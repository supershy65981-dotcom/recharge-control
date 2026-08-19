from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .constants import IMPLEMENTATION_ROOT, ROOT
from .guards import BoundaryViolation, SHA256_RE, is_reparse_point, normalize_relative


MANIFEST_FIELDS = {
    "schema_version",
    "group",
    "delivery_mode",
    "contract_version",
    "artifacts",
    "attestations",
    "notes",
}
ARTIFACT_FIELDS = {"path", "sha256", "role", "release_object"}
ARTIFACT_ROLES = {
    "source",
    "contract",
    "synthetic_test",
    "migration_up",
    "migration_down_or_forward_repair",
    "rollback_material",
    "build_metadata",
    "handoff_patch",
}
RELEASE_OBJECTS = {
    "recharge-app",
    "recharge-control",
    "02-store-contract-candidate-patch",
}
CONTRACT_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


@dataclass(slots=True)
class GroupInventory:
    group: str
    owner: str
    root: str
    delivery_mode: str
    release_objects: list[str]
    status: str = "READY"
    observed_present: list[str] = field(default_factory=list)
    observed_absent: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    manifest_roles: list[str] = field(default_factory=list)

    def finalize(self) -> None:
        if self.blocked:
            self.status = "BLOCKED"
        elif self.pending:
            self.status = "PENDING"
        else:
            self.status = "READY"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def load_json(path: Path) -> Mapping[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return value


def load_targets(path: Path | None = None) -> Mapping[str, Any]:
    value = load_json(path or ROOT / "config" / "targets.json")
    if value.get("schema_version") != "1.0" or not isinstance(value.get("groups"), dict):
        raise ValueError("unsupported or malformed targets configuration")
    return value


def _directory_has_regular_file(path: Path) -> bool:
    if not path.is_dir() or is_reparse_point(path):
        return False
    for current, directories, names in os.walk(path, followlinks=False):
        current_path = Path(current)
        directories[:] = [
            name
            for name in directories
            if not is_reparse_point(current_path / name)
        ]
        if any((current_path / name).is_file() for name in names):
            return True
    return False


def _validate_manifest(
    path: Path,
    *,
    group: str,
    expected_mode: str,
    group_root: Path,
    required_roles: set[str],
    required_attestations: set[str],
    required_paths: set[str],
    allowed_release_objects: set[str],
) -> tuple[list[str], list[str], list[str]]:
    pending: list[str] = []
    blocked: list[str] = []
    roles: list[str] = []
    if is_reparse_point(path):
        return pending, ["delivery manifest is a link/reparse point"], roles
    try:
        if path.stat().st_size > 1024 * 1024:
            return pending, ["delivery manifest exceeds 1 MiB"], roles
        manifest = load_json(path)
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        return pending, ["delivery manifest is unreadable or invalid JSON"], roles

    if manifest.get("schema_version") != "1.0":
        blocked.append("delivery manifest schema_version is not 1.0")
    extra_manifest_fields = sorted(set(manifest).difference(MANIFEST_FIELDS))
    if extra_manifest_fields:
        blocked.append("delivery manifest has unsupported top-level fields")
    if manifest.get("group") != group:
        blocked.append("delivery manifest group does not match target")
    if manifest.get("delivery_mode") != expected_mode:
        blocked.append("delivery manifest mode does not match frozen ownership")
    contract_version = manifest.get("contract_version")
    if contract_version is not None and (
        not isinstance(contract_version, str)
        or not CONTRACT_VERSION_RE.fullmatch(contract_version)
    ):
        blocked.append("delivery manifest contract_version is invalid")
    notes = manifest.get("notes")
    if notes is not None and (not isinstance(notes, str) or len(notes) > 2000):
        blocked.append("delivery manifest notes are invalid")
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        blocked.append("delivery manifest artifacts must be a non-empty list")
        return pending, blocked, roles

    seen: set[str] = set()
    for index, artifact in enumerate(artifacts):
        if not isinstance(artifact, dict):
            blocked.append(f"artifact[{index}] is not an object")
            continue
        if set(artifact).difference(ARTIFACT_FIELDS):
            blocked.append(f"artifact[{index}] has unsupported fields")
        try:
            relative = normalize_relative(artifact.get("path"))
        except (BoundaryViolation, TypeError):
            blocked.append(f"artifact[{index}] has an unsafe path")
            continue
        if relative in seen:
            blocked.append(f"artifact path is duplicated: {relative}")
            continue
        seen.add(relative)
        candidate = group_root / Path(relative)
        if not candidate.is_file() or is_reparse_point(candidate):
            pending.append(f"manifest artifact unavailable: {relative}")
        digest = artifact.get("sha256")
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            blocked.append(f"artifact[{index}] has an invalid SHA-256 declaration")
        role = artifact.get("role")
        if role not in ARTIFACT_ROLES:
            blocked.append(f"artifact[{index}] has an invalid role")
        else:
            roles.append(role)
        release_object = artifact.get("release_object")
        if release_object is not None and (
            release_object not in RELEASE_OBJECTS
            or release_object not in allowed_release_objects
        ):
            blocked.append(f"artifact[{index}] has an unauthorized release object")

    missing_declarations = sorted(required_paths.difference(seen))
    pending.extend(
        f"required artifact is not declared in manifest: {relative}"
        for relative in missing_declarations
    )
    missing_roles = sorted(required_roles.difference(roles))
    pending.extend(f"manifest role missing: {role}" for role in missing_roles)
    attestations = manifest.get("attestations")
    if not isinstance(attestations, dict):
        blocked.append("delivery manifest attestations must be an object")
    else:
        if any(not isinstance(value, bool) for value in attestations.values()):
            blocked.append("delivery manifest attestations must be boolean")
        pending.extend(
            f"owner attestation missing or false: {name}"
            for name in sorted(required_attestations)
            if attestations.get(name) is not True
        )
    return pending, blocked, sorted(set(roles))


def inventory(
    targets: Mapping[str, Any] | None = None,
    *,
    implementation_root: Path = IMPLEMENTATION_ROOT,
) -> list[GroupInventory]:
    targets = targets or load_targets()
    groups = targets["groups"]
    results: list[GroupInventory] = []
    implementation_root = implementation_root.resolve(strict=True)

    for group, raw in sorted(groups.items()):
        if not isinstance(raw, dict):
            raise ValueError(f"target {group} must be an object")
        root_name = normalize_relative(str(raw["root"]))
        group_root = implementation_root / root_name
        item = GroupInventory(
            group=group,
            owner=str(raw["owner"]),
            root=str(group_root),
            delivery_mode=str(raw["delivery_mode"]),
            release_objects=list(raw.get("release_objects", [])),
        )
        if not group_root.is_dir() or is_reparse_point(group_root):
            item.blocked.append("group root is absent or is a link/reparse point")
            item.finalize()
            results.append(item)
            continue

        for relative_value in raw.get("observed_paths", []):
            relative = normalize_relative(relative_value)
            candidate = group_root / Path(relative)
            if candidate.is_file() and not is_reparse_point(candidate):
                item.observed_present.append(relative)
            else:
                item.observed_absent.append(relative)

        for relative_value in raw.get("required_paths", []):
            relative = normalize_relative(relative_value)
            candidate = group_root / Path(relative)
            if not candidate.is_file() or is_reparse_point(candidate):
                item.pending.append(f"required file unavailable: {relative}")

        for relative_value in raw.get("required_nonempty_directories", []):
            relative = normalize_relative(relative_value)
            if not _directory_has_regular_file(group_root / Path(relative)):
                item.pending.append(f"required directory has no regular file: {relative}")

        if raw.get("requires_manifest", False):
            manifest_name = normalize_relative(str(targets["manifest_name"]))
            manifest_path = group_root / Path(manifest_name)
            if not manifest_path.is_file():
                item.pending.append(f"required delivery manifest unavailable: {manifest_name}")
            else:
                pending, blocked, roles = _validate_manifest(
                    manifest_path,
                    group=group,
                    expected_mode=item.delivery_mode,
                    group_root=group_root,
                    required_roles=set(raw.get("required_manifest_roles", [])),
                    required_attestations=set(raw.get("required_attestations", [])),
                    required_paths={
                        normalize_relative(value)
                        for value in raw.get("required_paths", [])
                    },
                    allowed_release_objects=set(raw.get("release_objects", []))
                    | (
                        {"02-store-contract-candidate-patch"}
                        if group == "02"
                        else set()
                    ),
                )
                item.pending.extend(pending)
                item.blocked.extend(blocked)
                item.manifest_roles = roles

        if group == "02" and item.release_objects:
            item.blocked.append("group 02 must remain handoff-only")
        item.finalize()
        results.append(item)
    return results


def inventory_summary(items: list[GroupInventory]) -> dict[str, Any]:
    counts = {"READY": 0, "PENDING": 0, "BLOCKED": 0}
    for item in items:
        counts[item.status] += 1
    overall = "BLOCKED" if counts["BLOCKED"] else "PENDING" if counts["PENDING"] else "READY"
    return {
        "status": overall,
        "counts": counts,
        "groups": [item.to_dict() for item in items],
    }
