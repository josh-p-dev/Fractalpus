# wiring-exempt: reason=Exorcise P4-C disjoint lane (#3613) owns blood_subtractive_parity_gate.py; #8498 adds --audit-workspace-crates parity gate mode; CI workflow and sovereign/__init__.py wiring queued in post-merge integration wave expiry=2027-06-30
"""Fail-closed subtractive parity gate for Blood cutover PRs.

Ensures that any PR claiming a Blood parity cutover actually deletes or thins
the superseded Python implementation instead of accumulating additive bloat.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "BloodSubtractiveParityReceiptV1"
RUNTIME_PARITY_SCHEMA_VERSION = "PureBloodSubtractiveRuntimeParityReceiptV1"
WORKSPACE_PARITY_SCHEMA_VERSION = "BloodWorkspaceCrateParityReceiptV1"

# #8498: tile_cohere_s0 (batch frame epoch + torn_frame_guard) and tile_coherence_s0
# (single-tile TTL/gen cache hit/invalidate) are actively wired with distinct APIs.
# Review expiry: 2027-06-30.
DOCUMENTED_DISTINCT_CRATE_SIBLINGS: frozenset[tuple[str, str]] = frozenset(
    {("tile_cohere_s0", "tile_coherence_s0")}
)

_EXCLUDED_SCAN_DIRS: frozenset[str] = frozenset({"target", ".git", ".blood", "build"})
_WORKSPACE_MEMBERS_RE = re.compile(r"members\s*:\s*\[(?P<body>.*?)\]", re.DOTALL)
_QUOTED_STRING_RE = re.compile(r'"([^"]+)"')
_PACKAGE_BLOCK_RE = re.compile(r"Package\s*\{(?P<body>[^}]*)\}", re.DOTALL)
_PACKAGE_NAME_RE = re.compile(r'\bname\s*:\s*"([^"]+)"')

_BRACE_RENAME_RE = re.compile(r"^(?P<prefix>.*?)\{(?P<old>.*?) => (?P<new>.*?)\}(?P<suffix>.*)$")


def _normalize_posix_path(path: str) -> str:
    """Normalize a repository-relative path to POSIX forward slashes."""
    normalized = path.replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _resolve_numstat_path(raw_path: str) -> tuple[str, bool]:
    """Resolve a git numstat path (handling rename syntax).

    Returns ``(new_path, is_rename)``.
    """
    raw = raw_path.strip()
    match = _BRACE_RENAME_RE.match(raw)
    if match:
        rebuilt = f"{match.group('prefix')}{match.group('new')}{match.group('suffix')}"
        # Collapse any accidental double slashes when old/new is empty.
        rebuilt = re.sub(r"/{2,}", "/", rebuilt)
        return _normalize_posix_path(rebuilt), True
    if " => " in raw:
        _, new_path = raw.rsplit(" => ", 1)
        return _normalize_posix_path(new_path), True
    return _normalize_posix_path(raw), False


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _compute_receipt_sha256(payload_without_timestamp: dict[str, Any]) -> str:
    digest = hashlib.sha256(_canonical_json(payload_without_timestamp).encode("utf-8"))
    return digest.hexdigest()


@dataclass(frozen=True)
class BloodParityCutoverDeclaration:
    """Declaration of a Blood crate superseding one or more Python modules."""

    crate_name: str
    blood_paths: tuple[str, ...]
    superseded_python_paths: tuple[str, ...]
    facade_mode: bool = False
    max_facade_loc: int = 80
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "crate_name": self.crate_name,
            "blood_paths": list(self.blood_paths),
            "superseded_python_paths": list(self.superseded_python_paths),
            "facade_mode": self.facade_mode,
            "max_facade_loc": self.max_facade_loc,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class PythonDiffStat:
    """Diff statistics for a single Python file."""

    path: str
    added_loc: int
    deleted_loc: int
    status: str  # "deleted" | "modified" | "added" | "renamed"
    remaining_loc: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": _normalize_posix_path(self.path),
            "added_loc": self.added_loc,
            "deleted_loc": self.deleted_loc,
            "status": self.status,
            "remaining_loc": self.remaining_loc,
        }


@dataclass(frozen=True)
class CutoverViolation:
    """A single fail-closed violation of the subtractive parity contract."""

    code: str
    crate_name: str
    path: str | None
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "crate_name": self.crate_name,
            "path": self.path,
            "message": self.message,
        }


@dataclass(frozen=True)
class BloodSubtractiveParityReceiptV1:
    """Deterministic receipt emitted by the Blood subtractive parity gate."""

    passed: bool
    verdict: Literal["PASS", "FAIL", "NOT_APPLICABLE"]
    declarations_checked: int
    total_python_added_loc: int
    total_python_deleted_loc: int
    net_python_loc_delta: int
    superseded_modules_deleted: tuple[str, ...]
    superseded_modules_thinned: tuple[str, ...]
    violations: tuple[CutoverViolation, ...]
    receipt_sha256: str
    timestamp_utc: str
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "passed": self.passed,
            "verdict": self.verdict,
            "declarations_checked": self.declarations_checked,
            "total_python_added_loc": self.total_python_added_loc,
            "total_python_deleted_loc": self.total_python_deleted_loc,
            "net_python_loc_delta": self.net_python_loc_delta,
            "superseded_modules_deleted": list(self.superseded_modules_deleted),
            "superseded_modules_thinned": list(self.superseded_modules_thinned),
            "violations": [v.to_dict() for v in self.violations],
            "receipt_sha256": self.receipt_sha256,
            "timestamp_utc": self.timestamp_utc,
        }


def _parse_name_status(name_status_output: str) -> dict[str, str]:
    """Map normalized POSIX path -> status ('deleted' | 'modified' | 'added' | 'renamed')."""
    status_map: dict[str, str] = {}
    if "\x00" in name_status_output:
        tokens = name_status_output.split("\x00")
        idx = 0
        while idx < len(tokens):
            raw_status = tokens[idx].strip()
            idx += 1
            if not raw_status:
                continue
            code = raw_status[0].upper()
            if code in ("R", "C") and idx + 1 < len(tokens):
                _old_path = tokens[idx]
                new_path = tokens[idx + 1]
                idx += 2
                target = _normalize_posix_path(new_path)
                status_map[target] = "renamed" if code == "R" else "added"
            elif idx < len(tokens):
                path = tokens[idx]
                idx += 1
                target = _normalize_posix_path(path)
                if code == "D":
                    status_map[target] = "deleted"
                elif code == "A":
                    status_map[target] = "added"
                elif code == "M":
                    status_map[target] = "modified"
                else:
                    status_map[target] = "modified"
        return status_map

    for line in name_status_output.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        raw_status = parts[0].strip()
        code = raw_status[0].upper()
        if code == "R" and len(parts) >= 3:
            target = _normalize_posix_path(parts[2])
            status_map[target] = "renamed"
        elif code == "D":
            target = _normalize_posix_path(parts[1])
            status_map[target] = "deleted"
        elif code == "A":
            target = _normalize_posix_path(parts[1])
            status_map[target] = "added"
        elif code == "M":
            target = _normalize_posix_path(parts[1])
            status_map[target] = "modified"
        else:
            target = _normalize_posix_path(parts[-1])
            status_map[target] = "modified"
    return status_map


def parse_git_numstat(
    numstat_output: str,
    name_status_output: str = "",
) -> tuple[PythonDiffStat, ...]:
    """Parse ``git diff --numstat`` (plus optional ``--name-status``) for ``.py`` files."""
    status_map = _parse_name_status(name_status_output)
    stats: list[PythonDiffStat] = []

    if "\x00" in numstat_output:
        tokens = numstat_output.split("\x00")
        idx = 0
        while idx < len(tokens):
            entry = tokens[idx]
            idx += 1
            if not entry:
                continue
            parts = entry.split("\t", 2)
            if len(parts) != 3:
                continue
            added_raw, deleted_raw, raw_path = parts
            if raw_path == "" and idx + 1 < len(tokens):
                _old_path = tokens[idx]
                new_path = tokens[idx + 1]
                idx += 2
                path = _normalize_posix_path(new_path)
                is_rename = True
            else:
                path, is_rename = _resolve_numstat_path(raw_path)
            if not path.endswith(".py"):
                continue

            added_loc = 0 if added_raw == "-" else int(added_raw)
            deleted_loc = 0 if deleted_raw == "-" else int(deleted_raw)

            if path in status_map:
                status = status_map[path]
            elif is_rename:
                status = "renamed"
            elif added_loc == 0 and deleted_loc > 0:
                status = "modified"
            elif added_loc > 0 and deleted_loc == 0:
                status = "added"
            else:
                status = "modified"

            stats.append(
                PythonDiffStat(
                    path=path,
                    added_loc=added_loc,
                    deleted_loc=deleted_loc,
                    status=status,
                )
            )
        return tuple(stats)

    for line in numstat_output.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        added_raw, deleted_raw, raw_path = parts
        path, is_rename = _resolve_numstat_path(raw_path)
        if not path.endswith(".py"):
            continue

        added_loc = 0 if added_raw == "-" else int(added_raw)
        deleted_loc = 0 if deleted_raw == "-" else int(deleted_raw)

        if path in status_map:
            status = status_map[path]
        elif is_rename:
            status = "renamed"
        elif added_loc == 0 and deleted_loc > 0:
            status = "modified"
        elif added_loc > 0 and deleted_loc == 0:
            status = "added"
        else:
            status = "modified"

        stats.append(
            PythonDiffStat(
                path=path,
                added_loc=added_loc,
                deleted_loc=deleted_loc,
                status=status,
            )
        )

    return tuple(stats)


def _as_str_tuple(value: Any, field_name: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"Field '{field_name}' must be a list of strings")
    normalized = tuple(_normalize_posix_path(item) for item in value if item.strip())
    if not allow_empty and not normalized:
        raise ValueError(f"Field '{field_name}' must be a non-empty list of strings")
    return normalized


def parse_parity_manifest(manifest_path: str | Path) -> tuple[BloodParityCutoverDeclaration, ...]:
    """Load and validate a JSON parity cutover manifest.

    Accepts either ``{"declarations": [...]}`` or a top-level JSON list.
    Raises ``ValueError`` (fail-closed) on malformed JSON or invalid schema.
    """
    path = Path(manifest_path)
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Unable to read manifest '{path}': {exc}") from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed JSON in manifest '{path}': {exc}") from exc

    if isinstance(data, dict):
        if "declarations" not in data or not isinstance(data["declarations"], list):
            raise ValueError("Manifest object must contain a 'declarations' list")
        entries = data["declarations"]
    elif isinstance(data, list):
        entries = data
    else:
        raise ValueError("Manifest root must be a JSON object or list")  # noqa: TRY004

    declarations: list[BloodParityCutoverDeclaration] = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"Declaration at index {idx} must be a JSON object")  # noqa: TRY004

        crate_name = entry.get("crate_name")
        if not isinstance(crate_name, str) or not crate_name.strip():
            raise ValueError(f"Declaration at index {idx} missing valid 'crate_name'")

        if "superseded_python_paths" not in entry:
            raise ValueError(
                f"Declaration '{crate_name}' missing required 'superseded_python_paths'"
            )
        superseded = _as_str_tuple(
            entry["superseded_python_paths"],
            "superseded_python_paths",
            allow_empty=True,
        )

        blood_paths_raw = entry.get("blood_paths", [])
        blood_paths = _as_str_tuple(blood_paths_raw, "blood_paths", allow_empty=True)

        facade_mode = entry.get("facade_mode", False)
        if not isinstance(facade_mode, bool):
            raise ValueError(  # noqa: TRY004
                f"Declaration '{crate_name}' field 'facade_mode' must be a boolean"
            )

        max_facade_loc = entry.get("max_facade_loc", 80)
        if isinstance(max_facade_loc, bool) or not isinstance(max_facade_loc, int) or max_facade_loc < 0:
            raise ValueError(
                f"Declaration '{crate_name}' field 'max_facade_loc' must be a non-negative integer"
            )

        notes = entry.get("notes", "")
        if not isinstance(notes, str):
            raise ValueError(f"Declaration '{crate_name}' field 'notes' must be a string")  # noqa: TRY004

        declarations.append(
            BloodParityCutoverDeclaration(
                crate_name=crate_name.strip(),
                blood_paths=blood_paths,
                superseded_python_paths=superseded,
                facade_mode=facade_mode,
                max_facade_loc=max_facade_loc,
                notes=notes,
            )
        )

    return tuple(declarations)


def _count_file_lines(file_path: Path) -> int:
    with file_path.open("r", encoding="utf-8", errors="replace") as handle:
        return sum(1 for _ in handle)


def _build_receipt(
    *,
    passed: bool,
    verdict: Literal["PASS", "FAIL", "NOT_APPLICABLE"],
    declarations_checked: int,
    total_python_added_loc: int,
    total_python_deleted_loc: int,
    superseded_modules_deleted: tuple[str, ...],
    superseded_modules_thinned: tuple[str, ...],
    violations: tuple[CutoverViolation, ...],
) -> BloodSubtractiveParityReceiptV1:
    net_delta = total_python_added_loc - total_python_deleted_loc
    deterministic_payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "passed": passed,
        "verdict": verdict,
        "declarations_checked": declarations_checked,
        "total_python_added_loc": total_python_added_loc,
        "total_python_deleted_loc": total_python_deleted_loc,
        "net_python_loc_delta": net_delta,
        "superseded_modules_deleted": list(superseded_modules_deleted),
        "superseded_modules_thinned": list(superseded_modules_thinned),
        "violations": [v.to_dict() for v in violations],
    }
    sha256 = _compute_receipt_sha256(deterministic_payload)
    return BloodSubtractiveParityReceiptV1(
        schema_version=SCHEMA_VERSION,
        passed=passed,
        verdict=verdict,
        declarations_checked=declarations_checked,
        total_python_added_loc=total_python_added_loc,
        total_python_deleted_loc=total_python_deleted_loc,
        net_python_loc_delta=net_delta,
        superseded_modules_deleted=superseded_modules_deleted,
        superseded_modules_thinned=superseded_modules_thinned,
        violations=violations,
        receipt_sha256=sha256,
        timestamp_utc=_utc_now_iso(),
    )


def evaluate_subtractive_parity(
    declarations: Sequence[BloodParityCutoverDeclaration],
    python_diffs: Sequence[PythonDiffStat],
    *,
    repo_root: Path | None = None,
    enforce_pr_wide_net_reduction: bool = True,
) -> BloodSubtractiveParityReceiptV1:
    """Evaluate Blood parity cutover declarations against Python diff stats."""
    total_added = sum(stat.added_loc for stat in python_diffs)
    total_deleted = sum(stat.deleted_loc for stat in python_diffs)

    if not declarations:
        return _build_receipt(
            passed=True,
            verdict="NOT_APPLICABLE",
            declarations_checked=0,
            total_python_added_loc=total_added,
            total_python_deleted_loc=total_deleted,
            superseded_modules_deleted=(),
            superseded_modules_thinned=(),
            violations=(),
        )

    diff_by_path: dict[str, PythonDiffStat] = {
        _normalize_posix_path(stat.path): stat for stat in python_diffs
    }

    deleted_modules: list[str] = []
    thinned_modules: list[str] = []
    violations: list[CutoverViolation] = []

    for decl in declarations:
        if not decl.superseded_python_paths:
            violations.append(
                CutoverViolation(
                    code="MISSING_SUPERSEDED_PYTHON_PATHS",
                    crate_name=decl.crate_name,
                    path=None,
                    message=(
                        f"Blood cutover declaration '{decl.crate_name}' must list at least one "
                        "superseded Python path."
                    ),
                )
            )
            continue

        for raw_path in decl.superseded_python_paths:
            norm_path = _normalize_posix_path(raw_path)
            stat = diff_by_path.get(norm_path)
            if stat is None:
                violations.append(
                    CutoverViolation(
                        code="ADDITIVE_BLOAT_NO_PYTHON_DELETION",
                        crate_name=decl.crate_name,
                        path=norm_path,
                        message=(
                            f"Superseded Python module '{norm_path}' for crate '{decl.crate_name}' "
                            "was not deleted or thinned in the diff."
                        ),
                    )
                )
                continue

            if stat.status == "deleted":
                deleted_modules.append(norm_path)
                continue

            if decl.facade_mode:
                if stat.deleted_loc <= stat.added_loc:
                    violations.append(
                        CutoverViolation(
                            code="ADDITIVE_BLOAT_NET_PYTHON_GROWTH",
                            crate_name=decl.crate_name,
                            path=norm_path,
                            message=(
                                f"Facade module '{norm_path}' did not shrink "
                                f"(added={stat.added_loc}, deleted={stat.deleted_loc})."
                            ),
                        )
                    )
                    continue

                remaining = stat.remaining_loc
                if remaining is None and repo_root is not None:
                    candidate = repo_root / norm_path
                    if candidate.is_file():
                        remaining = _count_file_lines(candidate)

                if remaining is None:
                    violations.append(
                        CutoverViolation(
                            code="FACADE_EXCEEDS_MAX_LOC",
                            crate_name=decl.crate_name,
                            path=norm_path,
                            message=(
                                f"Facade module '{norm_path}' remaining LOC could not be "
                                f"determined (max_facade_loc={decl.max_facade_loc})."
                            ),
                        )
                    )
                    continue

                if remaining > decl.max_facade_loc:
                    violations.append(
                        CutoverViolation(
                            code="FACADE_EXCEEDS_MAX_LOC",
                            crate_name=decl.crate_name,
                            path=norm_path,
                            message=(
                                f"Facade module '{norm_path}' has {remaining} LOC, exceeding "
                                f"max_facade_loc={decl.max_facade_loc}."
                            ),
                        )
                    )
                    continue

                thinned_modules.append(norm_path)
            else:
                if stat.deleted_loc > stat.added_loc:
                    thinned_modules.append(norm_path)
                else:
                    violations.append(
                        CutoverViolation(
                            code="ADDITIVE_BLOAT_NET_PYTHON_GROWTH",
                            crate_name=decl.crate_name,
                            path=norm_path,
                            message=(
                                f"Superseded Python module '{norm_path}' grew or stayed flat "
                                f"(added={stat.added_loc}, deleted={stat.deleted_loc})."
                            ),
                        )
                    )

    if enforce_pr_wide_net_reduction and total_deleted <= total_added:
        violations.append(
            CutoverViolation(
                code="PR_NET_PYTHON_LOC_NOT_NEGATIVE",
                crate_name="*",
                path=None,
                message=(
                    f"PR-wide Python LOC delta must be negative "
                    f"(added={total_added}, deleted={total_deleted}, "
                    f"net={total_added - total_deleted})."
                ),
            )
        )

    passed = len(violations) == 0
    verdict: Literal["PASS", "FAIL"] = "PASS" if passed else "FAIL"
    return _build_receipt(
        passed=passed,
        verdict=verdict,
        declarations_checked=len(declarations),
        total_python_added_loc=total_added,
        total_python_deleted_loc=total_deleted,
        superseded_modules_deleted=tuple(deleted_modules),
        superseded_modules_thinned=tuple(thinned_modules),
        violations=tuple(violations),
    )


def _resolve_merge_base(repo_root: Path, base_ref: str, head_ref: str) -> str:
    cmd = ["git", "merge-base", base_ref, head_ref]
    proc = subprocess.run(
        cmd,
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git merge-base failed (rc={proc.returncode}): {' '.join(cmd)}\n{proc.stderr.strip()}"
        )
    return proc.stdout.strip()


def _count_git_blob_lines(repo_root: Path, rev: str, rel_path: str) -> int | None:
    cmd = ["git", "show", f"{rev}:{rel_path}"]
    proc = subprocess.run(
        cmd,
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        return None
    return len(proc.stdout.splitlines())


def _run_git_diff(repo_root: Path, base_ref: str, head_ref: str, flag: str) -> str:
    cmd = ["git", "diff", "--no-renames", "-z", flag, f"{base_ref}..{head_ref}"]
    proc = subprocess.run(
        cmd,
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git diff failed (rc={proc.returncode}): {' '.join(cmd)}\n{proc.stderr.strip()}"
        )
    return proc.stdout


def verify_git_range(
    repo_root: str | Path,
    base_ref: str,
    head_ref: str = "HEAD",
    *,
    manifest_path: str | Path | None = None,
    declarations: Sequence[BloodParityCutoverDeclaration] | None = None,
    enforce_pr_wide_net_reduction: bool = True,
) -> BloodSubtractiveParityReceiptV1:
    """Run git diff over ``base_ref..head_ref`` and evaluate subtractive parity."""
    root = Path(repo_root)
    if manifest_path is not None and declarations is not None:
        raise ValueError("Provide either 'manifest_path' or 'declarations', not both")
    if manifest_path is not None:
        resolved_declarations = parse_parity_manifest(manifest_path)
    elif declarations is not None:
        resolved_declarations = tuple(declarations)
    else:
        resolved_declarations = ()

    merge_base = _resolve_merge_base(root, base_ref, head_ref)
    numstat_output = _run_git_diff(root, merge_base, head_ref, "--numstat")
    name_status_output = _run_git_diff(root, merge_base, head_ref, "--name-status")
    python_diffs = tuple(
        replace(stat, remaining_loc=_count_git_blob_lines(root, head_ref, stat.path))
        if stat.status != "deleted"
        else stat
        for stat in parse_git_numstat(numstat_output, name_status_output)
    )

    return evaluate_subtractive_parity(
        resolved_declarations,
        python_diffs,
        repo_root=None,
        enforce_pr_wide_net_reduction=enforce_pr_wide_net_reduction,
    )


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return repr(value)


@dataclass(frozen=True)
class ParityMismatchDiagnostic:
    """Structured diagnostic describing a single Blood vs Python output mismatch."""

    case_id: str
    field_path: str
    expected_python_value: Any
    actual_blood_value: Any
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "field_path": self.field_path,
            "expected_python_value": _json_safe(self.expected_python_value),
            "actual_blood_value": _json_safe(self.actual_blood_value),
            "message": self.message,
        }


@dataclass(frozen=True)
class SubtractiveBenchmarkCase:
    """Executable Pure-Blood S0 vs Python fallback parity and latency benchmark case."""

    case_id: str
    blood_fn: Callable[[], Any]
    python_fn: Callable[[], Any]
    iterations: int = 1
    max_overhead_ratio: float = 1.0


@dataclass(frozen=True)
class SubtractiveCaseResult:
    """Per-case runtime parity and latency/overhead verification result."""

    case_id: str
    exact_parity: bool
    blood_latency_ms: float
    python_latency_ms: float
    latency_delta_ms: float
    overhead_reduction_pct: float
    speedup_ratio: float
    passed: bool
    mismatches: tuple[ParityMismatchDiagnostic, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "exact_parity": self.exact_parity,
            "blood_latency_ms": self.blood_latency_ms,
            "python_latency_ms": self.python_latency_ms,
            "latency_delta_ms": self.latency_delta_ms,
            "overhead_reduction_pct": self.overhead_reduction_pct,
            "speedup_ratio": self.speedup_ratio,
            "passed": self.passed,
            "mismatches": [m.to_dict() for m in self.mismatches],
        }


@dataclass(frozen=True)
class PureBloodSubtractiveRuntimeParityReceiptV1:
    """Deterministic receipt for Pure-Blood S0 vs Python fallback runtime parity."""

    passed: bool
    verdict: Literal["PASS", "FAIL"]
    cases_checked: int
    cases_passed: int
    exact_parity_all: bool
    total_blood_latency_ms: float
    total_python_latency_ms: float
    total_latency_delta_ms: float
    overall_overhead_reduction_pct: float
    results: tuple[SubtractiveCaseResult, ...]
    mismatches: tuple[ParityMismatchDiagnostic, ...]
    receipt_sha256: str
    timestamp_utc: str
    schema_version: str = RUNTIME_PARITY_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "passed": self.passed,
            "verdict": self.verdict,
            "cases_checked": self.cases_checked,
            "cases_passed": self.cases_passed,
            "exact_parity_all": self.exact_parity_all,
            "total_blood_latency_ms": self.total_blood_latency_ms,
            "total_python_latency_ms": self.total_python_latency_ms,
            "total_latency_delta_ms": self.total_latency_delta_ms,
            "overall_overhead_reduction_pct": self.overall_overhead_reduction_pct,
            "results": [r.to_dict() for r in self.results],
            "mismatches": [m.to_dict() for m in self.mismatches],
            "receipt_sha256": self.receipt_sha256,
            "timestamp_utc": self.timestamp_utc,
        }


def diff_parity_values(
    expected: Any,
    actual: Any,
    *,
    case_id: str,
    prefix: str = "$",
) -> tuple[ParityMismatchDiagnostic, ...]:
    """Recursively compare expected Python output against actual Blood output."""
    diagnostics: list[ParityMismatchDiagnostic] = []

    if isinstance(expected, Mapping) and isinstance(actual, Mapping):
        all_keys = sorted(set(expected.keys()) | set(actual.keys()), key=str)
        for key in all_keys:
            child_path = f"{prefix}.{key}"
            if key not in actual:
                diagnostics.append(
                    ParityMismatchDiagnostic(
                        case_id=case_id,
                        field_path=child_path,
                        expected_python_value=expected[key],
                        actual_blood_value=None,
                        message=f"Missing key '{key}' in Blood output.",
                    )
                )
            elif key not in expected:
                diagnostics.append(
                    ParityMismatchDiagnostic(
                        case_id=case_id,
                        field_path=child_path,
                        expected_python_value=None,
                        actual_blood_value=actual[key],
                        message=f"Unexpected key '{key}' in Blood output.",
                    )
                )
            else:
                diagnostics.extend(
                    diff_parity_values(
                        expected[key],
                        actual[key],
                        case_id=case_id,
                        prefix=child_path,
                    )
                )
        return tuple(diagnostics)

    if isinstance(expected, (list, tuple)) and isinstance(actual, (list, tuple)):
        if len(expected) != len(actual):
            diagnostics.append(
                ParityMismatchDiagnostic(
                    case_id=case_id,
                    field_path=prefix,
                    expected_python_value=len(expected),
                    actual_blood_value=len(actual),
                    message=(
                        f"Sequence length mismatch at '{prefix}': "
                        f"expected {len(expected)}, got {len(actual)}."
                    ),
                )
            )
        for idx in range(min(len(expected), len(actual))):
            diagnostics.extend(
                diff_parity_values(
                    expected[idx],
                    actual[idx],
                    case_id=case_id,
                    prefix=f"{prefix}[{idx}]",
                )
            )
        return tuple(diagnostics)

    if isinstance(expected, bool) != isinstance(actual, bool) or expected != actual:
        diagnostics.append(
            ParityMismatchDiagnostic(
                case_id=case_id,
                field_path=prefix,
                expected_python_value=expected,
                actual_blood_value=actual,
                message=(
                    f"Value mismatch at '{prefix}': "
                    f"expected {expected!r}, got {actual!r}."
                ),
            )
        )

    return tuple(diagnostics)


def evaluate_premeasured_subtractive_parity(
    samples: Sequence[Mapping[str, Any]],
    *,
    require_latency_reduction: bool = True,
) -> PureBloodSubtractiveRuntimeParityReceiptV1:
    """Evaluate pre-measured Pure-Blood S0 vs Python fallback parity and latency samples."""
    results: list[SubtractiveCaseResult] = []
    all_mismatches: list[ParityMismatchDiagnostic] = []

    for sample in samples:
        case_id = str(sample["case_id"])
        blood_output = sample["blood_output"]
        python_output = sample["python_output"]
        blood_ms = float(sample["blood_latency_ms"])
        python_ms = float(sample["python_latency_ms"])
        max_overhead_ratio = float(sample.get("max_overhead_ratio", 1.0))

        mismatches = diff_parity_values(python_output, blood_output, case_id=case_id)
        exact_parity = len(mismatches) == 0
        latency_delta_ms = blood_ms - python_ms
        overhead_reduction_pct = (
            ((python_ms - blood_ms) / python_ms) * 100.0 if python_ms > 0.0 else 0.0
        )
        if blood_ms > 0.0:
            speedup_ratio = python_ms / blood_ms
        elif python_ms > 0.0:
            speedup_ratio = python_ms / 1e-9
        else:
            speedup_ratio = 1.0

        if require_latency_reduction:
            if max_overhead_ratio == 1.0 and python_ms > 0.0:
                latency_ok = blood_ms < python_ms
            else:
                latency_ok = blood_ms <= python_ms * max_overhead_ratio
        else:
            latency_ok = True

        case_passed = exact_parity and latency_ok
        results.append(
            SubtractiveCaseResult(
                case_id=case_id,
                exact_parity=exact_parity,
                blood_latency_ms=blood_ms,
                python_latency_ms=python_ms,
                latency_delta_ms=latency_delta_ms,
                overhead_reduction_pct=overhead_reduction_pct,
                speedup_ratio=speedup_ratio,
                passed=case_passed,
                mismatches=mismatches,
            )
        )
        all_mismatches.extend(mismatches)

    cases_checked = len(results)
    cases_passed = sum(1 for item in results if item.passed)
    exact_parity_all = all(item.exact_parity for item in results)
    total_blood_ms = sum(item.blood_latency_ms for item in results)
    total_python_ms = sum(item.python_latency_ms for item in results)
    total_latency_delta_ms = total_blood_ms - total_python_ms
    overall_overhead_reduction_pct = (
        ((total_python_ms - total_blood_ms) / total_python_ms) * 100.0
        if total_python_ms > 0.0
        else 0.0
    )

    passed = cases_checked > 0 and cases_passed == cases_checked
    verdict: Literal["PASS", "FAIL"] = "PASS" if passed else "FAIL"

    deterministic_payload: dict[str, Any] = {
        "schema_version": RUNTIME_PARITY_SCHEMA_VERSION,
        "passed": passed,
        "verdict": verdict,
        "cases_checked": cases_checked,
        "cases_passed": cases_passed,
        "exact_parity_all": exact_parity_all,
        "total_blood_latency_ms": total_blood_ms,
        "total_python_latency_ms": total_python_ms,
        "total_latency_delta_ms": total_latency_delta_ms,
        "overall_overhead_reduction_pct": overall_overhead_reduction_pct,
        "results": [r.to_dict() for r in results],
        "mismatches": [m.to_dict() for m in all_mismatches],
    }
    receipt_sha256 = _compute_receipt_sha256(deterministic_payload)

    return PureBloodSubtractiveRuntimeParityReceiptV1(
        schema_version=RUNTIME_PARITY_SCHEMA_VERSION,
        passed=passed,
        verdict=verdict,
        cases_checked=cases_checked,
        cases_passed=cases_passed,
        exact_parity_all=exact_parity_all,
        total_blood_latency_ms=total_blood_ms,
        total_python_latency_ms=total_python_ms,
        total_latency_delta_ms=total_latency_delta_ms,
        overall_overhead_reduction_pct=overall_overhead_reduction_pct,
        results=tuple(results),
        mismatches=tuple(all_mismatches),
        receipt_sha256=receipt_sha256,
        timestamp_utc=_utc_now_iso(),
    )


def verify_pure_blood_subtractive_parity(
    cases: Sequence[SubtractiveBenchmarkCase],
    *,
    require_latency_reduction: bool = True,
) -> PureBloodSubtractiveRuntimeParityReceiptV1:
    """Execute Pure-Blood S0 vs Python fallback benchmark cases and verify parity + latency."""
    samples: list[dict[str, Any]] = []
    for case in cases:
        iterations = max(1, case.iterations)

        blood_output: Any = None
        blood_start = time.perf_counter()
        for _ in range(iterations):
            blood_output = case.blood_fn()
        blood_total_ms = (time.perf_counter() - blood_start) * 1000.0
        blood_avg_ms = blood_total_ms / iterations

        python_output: Any = None
        python_start = time.perf_counter()
        for _ in range(iterations):
            python_output = case.python_fn()
        python_total_ms = (time.perf_counter() - python_start) * 1000.0
        python_avg_ms = python_total_ms / iterations

        samples.append(
            {
                "case_id": case.case_id,
                "blood_output": blood_output,
                "python_output": python_output,
                "blood_latency_ms": blood_avg_ms,
                "python_latency_ms": python_avg_ms,
                "max_overhead_ratio": case.max_overhead_ratio,
            }
        )

    return evaluate_premeasured_subtractive_parity(
        samples,
        require_latency_reduction=require_latency_reduction,
    )


@dataclass(frozen=True)
class WorkspaceCrateParityReceiptV1:
    """Deterministic receipt for Blood workspace.blood crate parity."""

    passed: bool
    verdict: Literal["PASS", "FAIL"]
    native_root: str
    workspace_members_count: int
    production_crates_count: int
    excluded_negative_test_crates: tuple[str, ...]
    unlinked_non_test_crates: tuple[str, ...]
    duplicate_crate_stems: tuple[str, ...]
    violations: tuple[CutoverViolation, ...]
    receipt_sha256: str
    timestamp_utc: str
    schema_version: str = WORKSPACE_PARITY_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "passed": self.passed,
            "verdict": self.verdict,
            "native_root": self.native_root,
            "workspace_members_count": self.workspace_members_count,
            "production_crates_count": self.production_crates_count,
            "excluded_negative_test_crates": list(self.excluded_negative_test_crates),
            "unlinked_non_test_crates": list(self.unlinked_non_test_crates),
            "duplicate_crate_stems": list(self.duplicate_crate_stems),
            "violations": [v.to_dict() for v in self.violations],
            "receipt_sha256": self.receipt_sha256,
            "timestamp_utc": self.timestamp_utc,
        }


def is_negative_compile_test_crate(rel_posix_path: str) -> bool:
    """Return True if any path segment is a negative compile-test crate directory."""
    norm = _normalize_posix_path(rel_posix_path)
    for seg in norm.split("/"):
        if seg in ("neg_compile_test", "negative_compile") or seg.startswith("neg_"):
            return True
    return False


def _strip_line_comments(text: str) -> str:
    return "\n".join(line.split("//", 1)[0] for line in text.splitlines())


def parse_workspace_members(workspace_text: str) -> tuple[str, ...]:
    """Parse ``members: [...]`` literal strings from ``workspace.blood``."""
    stripped = _strip_line_comments(workspace_text)
    match = _WORKSPACE_MEMBERS_RE.search(stripped)
    if not match:
        return ()
    return tuple(_normalize_posix_path(m.group(1)) for m in _QUOTED_STRING_RE.finditer(match.group("body")))


def parse_package_name(package_text: str) -> str | None:
    """Parse ``name: "..."`` from ``Package { ... }`` in ``package.blood``."""
    stripped = _strip_line_comments(package_text)
    pkg_match = _PACKAGE_BLOCK_RE.search(stripped)
    haystack = pkg_match.group("body") if pkg_match else stripped
    name_match = _PACKAGE_NAME_RE.search(haystack)
    return name_match.group(1).strip() if name_match else None


def _normalize_crate_stem(name: str) -> str:
    stem = name.strip().lower().replace("-", "_")
    stem = stem.removesuffix("_s0")
    stem = stem.replace("coherence", "cohere")
    return stem


def audit_workspace_crate_parity(
    native_root: str | Path,
    *,
    workspace_file: str | Path | None = None,
    allowed_distinct_pairs: frozenset[tuple[str, str]] | None = None,
) -> WorkspaceCrateParityReceiptV1:
    """Audit ``workspace.blood`` member parity against ``package.blood`` crates on disk."""
    root = Path(native_root)
    ws_path = Path(workspace_file) if workspace_file is not None else root / "workspace.blood"
    allowed_pairs = (
        DOCUMENTED_DISTINCT_CRATE_SIBLINGS
        if allowed_distinct_pairs is None
        else frozenset(tuple(sorted(pair)) for pair in allowed_distinct_pairs)
    )
    normalized_allowed = frozenset(
        (pair[0], pair[1]) if pair[0] <= pair[1] else (pair[1], pair[0])
        for pair in allowed_pairs
    )

    workspace_text = ws_path.read_text(encoding="utf-8")
    members = parse_workspace_members(workspace_text)
    member_set: set[str] = set()
    violations: list[CutoverViolation] = []

    seen_members: set[str] = set()
    for member in members:
        norm = _normalize_posix_path(member)
        if norm in seen_members:
            violations.append(
                CutoverViolation(
                    code="DUPLICATE_WORKSPACE_MEMBER",
                    crate_name=norm,
                    path=norm,
                    message=f"Duplicate workspace member entry '{norm}' in workspace.blood.",
                )
            )
        seen_members.add(norm)
        member_set.add(norm)

    excluded_neg: list[str] = []
    production_crates: list[tuple[str, str]] = []  # (rel_dir, package_name)

    for pkg_path in sorted(root.rglob("package.blood")):
        rel_parts = pkg_path.relative_to(root).parts
        if any(part in _EXCLUDED_SCAN_DIRS for part in rel_parts):
            continue
        rel_dir = pkg_path.parent.relative_to(root).as_posix()
        norm_dir = "." if rel_dir in ("", ".") else _normalize_posix_path(rel_dir)
        if is_negative_compile_test_crate(norm_dir):
            excluded_neg.append(norm_dir)
            continue
        pkg_text = pkg_path.read_text(encoding="utf-8", errors="replace")
        pkg_name = parse_package_name(pkg_text) or Path(norm_dir).name
        production_crates.append((norm_dir, pkg_name))

    unlinked: list[str] = []
    for norm_dir, pkg_name in production_crates:
        if norm_dir not in member_set:
            unlinked.append(norm_dir)
            violations.append(
                CutoverViolation(
                    code="UNLINKED_NON_TEST_CRATE",
                    crate_name=pkg_name,
                    path=norm_dir,
                    message=(
                        f"Non-test crate '{norm_dir}' (package '{pkg_name}') is missing "
                        "from workspace.blood members."
                    ),
                )
            )

    by_name: dict[str, list[str]] = {}
    for norm_dir, pkg_name in production_crates:
        by_name.setdefault(pkg_name, []).append(norm_dir)
    for pkg_name, dirs in sorted(by_name.items()):
        if len(dirs) > 1:
            violations.append(
                CutoverViolation(
                    code="DUPLICATE_CRATE_NAME",
                    crate_name=pkg_name,
                    path=dirs[0],
                    message=(
                        f"Duplicate Package.name '{pkg_name}' across crates: "
                        f"{', '.join(sorted(dirs))}."
                    ),
                )
            )

    duplicate_stems: list[str] = []
    by_stem: dict[str, list[str]] = {}
    for norm_dir, pkg_name in production_crates:
        stem = _normalize_crate_stem(pkg_name)
        by_stem.setdefault(stem, []).append(pkg_name)
    for stem, names in sorted(by_stem.items()):
        unique_names = sorted(set(names))
        if len(unique_names) < 2:
            continue
        for idx in range(len(unique_names)):
            for jdx in range(idx + 1, len(unique_names)):
                pair = (unique_names[idx], unique_names[jdx])
                if pair in normalized_allowed:
                    continue
                duplicate_stems.append(f"{pair[0]}:{pair[1]}")
                violations.append(
                    CutoverViolation(
                        code="DUPLICATE_CRATE_STEM",
                        crate_name=pair[0],
                        path=None,
                        message=(
                            f"Crate stem collision ({stem!r}) between "
                            f"'{pair[0]}' and '{pair[1]}'."
                        ),
                    )
                )

    passed = len(violations) == 0
    verdict: Literal["PASS", "FAIL"] = "PASS" if passed else "FAIL"
    deterministic_payload: dict[str, Any] = {
        "schema_version": WORKSPACE_PARITY_SCHEMA_VERSION,
        "passed": passed,
        "verdict": verdict,
        "native_root": _normalize_posix_path(str(root)),
        "workspace_members_count": len(members),
        "production_crates_count": len(production_crates),
        "excluded_negative_test_crates": sorted(excluded_neg),
        "unlinked_non_test_crates": sorted(unlinked),
        "duplicate_crate_stems": sorted(duplicate_stems),
        "violations": [v.to_dict() for v in violations],
    }
    receipt_sha256 = _compute_receipt_sha256(deterministic_payload)

    return WorkspaceCrateParityReceiptV1(
        schema_version=WORKSPACE_PARITY_SCHEMA_VERSION,
        passed=passed,
        verdict=verdict,
        native_root=_normalize_posix_path(str(root)),
        workspace_members_count=len(members),
        production_crates_count=len(production_crates),
        excluded_negative_test_crates=tuple(sorted(excluded_neg)),
        unlinked_non_test_crates=tuple(sorted(unlinked)),
        duplicate_crate_stems=tuple(sorted(duplicate_stems)),
        violations=tuple(violations),
        receipt_sha256=receipt_sha256,
        timestamp_utc=_utc_now_iso(),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail-closed subtractive parity gate for Blood cutover PRs."
    )
    parser.add_argument("--repo-root", default=".", help="Path to git repository root.")
    parser.add_argument("--base-ref", default=None, help="Base git ref for comparison.")
    parser.add_argument("--head-ref", default="HEAD", help="Head git ref for comparison.")
    parser.add_argument("--manifest", default=None, help="Path to JSON parity manifest.")
    parser.add_argument("--json-out", default=None, help="Optional path to write JSON receipt.")
    parser.add_argument(
        "--audit-workspace-crates",
        action="store_true",
        help="Audit fractalpus-native/workspace.blood crate parity instead of git diff.",
    )
    parser.add_argument(
        "--native-root",
        default=None,
        help="Path to fractalpus-native directory (defaults to <repo-root>/fractalpus-native).",
    )
    parser.add_argument(
        "--no-pr-wide-net-reduction",
        action="store_true",
        help="Disable the PR-wide net negative Python LOC check.",
    )

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 2

    if args.audit_workspace_crates:
        native_root = (
            Path(args.native_root)
            if args.native_root is not None
            else Path(args.repo_root) / "fractalpus-native"
        )
        try:
            ws_receipt = audit_workspace_crate_parity(native_root)
        except (OSError, ValueError) as exc:
            print(json.dumps({"error": str(exc)}, sort_keys=True))
            return 2
        rendered = _canonical_json(ws_receipt.to_dict())
        print(rendered)
        if args.json_out:
            out_path = Path(args.json_out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(rendered + "\n", encoding="utf-8")
        return 0 if ws_receipt.passed else 1

    if not args.base_ref:
        print(json.dumps({"error": "--base-ref is required unless --audit-workspace-crates is set"}, sort_keys=True))
        return 2

    try:
        receipt = verify_git_range(
            repo_root=args.repo_root,
            base_ref=args.base_ref,
            head_ref=args.head_ref,
            manifest_path=args.manifest,
            enforce_pr_wide_net_reduction=not args.no_pr_wide_net_reduction,
        )
    except (ValueError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc)}, sort_keys=True))
        return 2

    rendered = _canonical_json(receipt.to_dict())
    print(rendered)
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")

    return 0 if receipt.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
