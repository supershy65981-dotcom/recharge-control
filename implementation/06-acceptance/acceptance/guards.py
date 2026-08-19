from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Iterator, Mapping, Sequence


TEXT_EXTENSIONS = frozenset(
    {
        ".cjs",
        ".go",
        ".html",
        ".js",
        ".json",
        ".lock",
        ".md",
        ".mjs",
        ".mod",
        ".patch",
        ".py",
        ".sql",
        ".sum",
        ".toml",
        ".txt",
        ".yaml",
        ".yml",
    }
)
MAX_TEXT_BYTES = 2 * 1024 * 1024
SHA256_RE = re.compile(r"^[A-Fa-f0-9]{64}$")


@dataclass(frozen=True, slots=True)
class Finding:
    rule_id: str
    path: str
    line: int | None = None
    disposition: str = "BLOCK"
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class BoundaryViolation(RuntimeError):
    pass


def normalize_relative(value: str) -> str:
    """Return a canonical manifest path or reject traversal/absolute input."""

    if not isinstance(value, str) or not value.strip():
        raise BoundaryViolation("relative path must be a non-empty string")
    raw = value.replace("\\", "/")
    pure = PurePosixPath(raw)
    if pure.is_absolute() or re.match(r"^[A-Za-z]:", raw):
        raise BoundaryViolation("absolute paths are forbidden")
    if any(part in {"", ".", ".."} for part in pure.parts):
        raise BoundaryViolation("path traversal or non-canonical segments are forbidden")
    return pure.as_posix()


def ensure_within(path: Path, roots: Sequence[Path]) -> Path:
    resolved = path.resolve(strict=False)
    for root in roots:
        try:
            resolved.relative_to(root.resolve(strict=True))
            return resolved
        except (ValueError, FileNotFoundError):
            continue
    raise BoundaryViolation("path is outside approved roots")


def is_reparse_point(path: Path) -> bool:
    try:
        value = path.lstat()
    except OSError:
        return False
    return path.is_symlink() or bool(
        getattr(value, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def has_reparse_component(path: Path, root: Path) -> bool:
    root = root.resolve(strict=True)
    candidate = path.absolute()
    try:
        relative = candidate.relative_to(root)
    except ValueError as exc:
        raise BoundaryViolation("path is outside its declared root") from exc
    current = root
    for part in relative.parts:
        current = current / part
        if is_reparse_point(current):
            return True
    return False


def iter_files_without_links(root: Path) -> tuple[list[Path], list[Finding]]:
    root = root.resolve(strict=True)
    files: list[Path] = []
    findings: list[Finding] = []
    for current, directories, names in os.walk(root, followlinks=False):
        current_path = Path(current)
        retained: list[str] = []
        for name in sorted(directories):
            candidate = current_path / name
            if is_reparse_point(candidate):
                findings.append(
                    Finding("PATH-REPARSE", candidate.relative_to(root).as_posix())
                )
            else:
                retained.append(name)
        directories[:] = retained
        for name in sorted(names):
            candidate = current_path / name
            relative = candidate.relative_to(root).as_posix()
            if is_reparse_point(candidate):
                findings.append(Finding("PATH-REPARSE", relative))
                continue
            if candidate.is_file():
                files.append(candidate)
    return files, findings


def _normalized_fragments(values: Iterable[str]) -> tuple[tuple[str, bool], ...]:
    result: list[tuple[str, bool]] = []
    for item in values:
        if not isinstance(item, str) or not item.strip("/\\"):
            continue
        normalized = item.replace("\\", "/")
        segment_only = normalized.startswith("/") and normalized.endswith("/")
        result.append((normalized.strip("/").casefold(), segment_only))
    return tuple(result)


def path_findings(
    path: Path,
    root: Path,
    *,
    forbidden_fragments: Iterable[str],
    forbidden_extensions: Iterable[str],
) -> list[Finding]:
    relative = path.relative_to(root).as_posix()
    normalized = f"/{relative.casefold()}/"
    segments = {part.casefold() for part in Path(relative).parts}
    findings: list[Finding] = []
    for fragment, segment_only in _normalized_fragments(forbidden_fragments):
        if (segment_only and fragment in segments) or (
            not segment_only and fragment in normalized
        ):
            findings.append(Finding("PATH-FORBIDDEN-FRAGMENT", relative))
            break
    forbidden_suffixes = {str(item).casefold() for item in forbidden_extensions}
    if path.suffix.casefold() in forbidden_suffixes:
        findings.append(Finding("PATH-FORBIDDEN-TYPE", relative))
    return findings


def scan_text_file(
    path: Path,
    root: Path,
    *,
    sensitive_patterns: Sequence[str],
    payment_patterns: Sequence[str],
    execution_patterns: Sequence[str],
    scan_payment_content: bool,
    scan_execution_content: bool,
) -> list[Finding]:
    relative = path.relative_to(root).as_posix()
    if path.suffix.casefold() not in TEXT_EXTENSIONS:
        return [Finding("CONTENT-NOT-TEXT", relative, detail="not opened")]
    try:
        size = path.stat().st_size
    except OSError:
        return [Finding("CONTENT-STAT-FAILED", relative)]
    if size > MAX_TEXT_BYTES:
        return [Finding("CONTENT-TOO-LARGE", relative, detail="not opened")]

    try:
        compiled_sensitive = [re.compile(item) for item in sensitive_patterns]
        compiled_payment = [re.compile(item) for item in payment_patterns]
        compiled_execution = [re.compile(item) for item in execution_patterns]
    except re.error as exc:
        raise BoundaryViolation("invalid scanner pattern in policy") from exc

    findings: list[Finding] = []
    try:
        with path.open("r", encoding="utf-8", errors="strict") as handle:
            for line_number, line in enumerate(handle, 1):
                if any(pattern.search(line) for pattern in compiled_sensitive):
                    findings.append(
                        Finding("CONTENT-SENSITIVE-MARKER", relative, line_number)
                    )
                if scan_payment_content and any(
                    pattern.search(line) for pattern in compiled_payment
                ):
                    findings.append(
                        Finding("CONTENT-PAYMENT-BOUNDARY", relative, line_number)
                    )
                if scan_execution_content and any(
                    pattern.search(line) for pattern in compiled_execution
                ):
                    findings.append(
                        Finding("CONTENT-EXECUTION-BOUNDARY", relative, line_number)
                    )
    except (OSError, UnicodeError):
        findings.append(Finding("CONTENT-READ-FAILED", relative))
    return findings


def scan_tree(
    root: Path,
    policy: Mapping[str, Any],
    *,
    chrome1_profile: bool = False,
) -> list[Finding]:
    """Scan an approved candidate without emitting matching content."""

    root = root.resolve(strict=True)
    forbidden = policy.get("forbidden", {})
    boundary = policy.get("boundary_scan", {})
    chrome = policy.get("chrome1_archive", {})
    execution = policy.get("execution_system", {})

    fragments = list(forbidden.get("path_fragments", []))
    extensions = list(forbidden.get("extensions", []))
    if chrome1_profile:
        fragments.extend(chrome.get("forbidden_path_fragments", []))
        extensions.extend(chrome.get("forbidden_file_types", []))

    files, findings = iter_files_without_links(root)
    allowed_top = set(chrome.get("allowed_top_level_directories", []))
    for path in files:
        relative = path.relative_to(root)
        if chrome1_profile and (
            not relative.parts or relative.parts[0] not in allowed_top
        ):
            findings.append(Finding("CHROME1-UNKNOWN-TOP-LEVEL", relative.as_posix()))
            continue

        blocked = path_findings(
            path,
            root,
            forbidden_fragments=fragments,
            forbidden_extensions=extensions,
        )
        findings.extend(blocked)
        if blocked:
            continue
        findings.extend(
            scan_text_file(
                path,
                root,
                sensitive_patterns=tuple(forbidden.get("sensitive_patterns", [])),
                payment_patterns=tuple(forbidden.get("payment_patterns", [])),
                execution_patterns=tuple(
                    execution.get("forbidden_code_patterns", [])
                ),
                scan_payment_content=path.suffix.casefold()
                in {".cjs", ".go", ".html", ".js", ".mjs", ".patch", ".py"},
                scan_execution_content=path.suffix.casefold()
                in {".cjs", ".go", ".html", ".js", ".mjs", ".py"},
            )
        )
    return findings


def scan_declared_files(
    root: Path,
    declared: Sequence[tuple[str, str]],
    policy: Mapping[str, Any],
    *,
    chrome1_profile: bool = False,
) -> list[Finding]:
    """Scan manifest-declared artifacts only; roles may allow hash-only binaries."""

    root = root.resolve(strict=True)
    forbidden = policy.get("forbidden", {})
    chrome = policy.get("chrome1_archive", {})
    execution = policy.get("execution_system", {})
    fragments = list(forbidden.get("path_fragments", []))
    extensions = list(forbidden.get("extensions", []))
    if chrome1_profile:
        fragments.extend(chrome.get("forbidden_path_fragments", []))
        extensions.extend(chrome.get("forbidden_file_types", []))
    text_roles = {
        "source",
        "contract",
        "synthetic_test",
        "migration_up",
        "migration_down_or_forward_repair",
        "handoff_patch",
        "archive_script",
        "sanitized_description",
        "integrity_evidence",
    }
    allowed_top = set(chrome.get("allowed_top_level_directories", []))
    findings: list[Finding] = []
    for relative_value, role in declared:
        try:
            relative = normalize_relative(relative_value)
        except BoundaryViolation:
            findings.append(Finding("MANIFEST-UNSAFE-PATH", "<declaration>"))
            continue
        path = root / Path(relative)
        if not path.is_file():
            findings.append(Finding("MANIFEST-FILE-MISSING", relative))
            continue
        if has_reparse_component(path, root):
            findings.append(Finding("PATH-REPARSE", relative))
            continue
        if chrome1_profile and (
            not Path(relative).parts or Path(relative).parts[0] not in allowed_top
        ):
            findings.append(Finding("CHROME1-UNKNOWN-TOP-LEVEL", relative))
            continue
        blocked = path_findings(
            path,
            root,
            forbidden_fragments=fragments,
            forbidden_extensions=extensions,
        )
        findings.extend(blocked)
        if blocked:
            continue
        if role in text_roles or path.suffix.casefold() in TEXT_EXTENSIONS:
            findings.extend(
                scan_text_file(
                    path,
                    root,
                    sensitive_patterns=tuple(
                        forbidden.get("sensitive_patterns", [])
                    ),
                    payment_patterns=tuple(forbidden.get("payment_patterns", [])),
                    execution_patterns=tuple(
                        execution.get("forbidden_code_patterns", [])
                    ),
                    scan_payment_content=path.suffix.casefold()
                    in {".cjs", ".go", ".html", ".js", ".mjs", ".patch", ".py"},
                    scan_execution_content=path.suffix.casefold()
                    in {".cjs", ".go", ".html", ".js", ".mjs", ".py"},
                )
            )
    return findings


def sha256_file(path: Path, roots: Sequence[Path]) -> str:
    safe = ensure_within(path, roots)
    if has_reparse_component(safe, next(root for root in roots if _contains(safe, root))):
        raise BoundaryViolation("linked files cannot be hashed")
    digest = hashlib.sha256()
    with safe.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest().upper()


def _contains(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=True))
        return True
    except (ValueError, FileNotFoundError):
        return False


def summarize_findings(findings: Sequence[Finding]) -> list[dict[str, Any]]:
    """Return only rule, path, line, and disposition; never matched values."""

    return [finding.to_dict() for finding in findings]
