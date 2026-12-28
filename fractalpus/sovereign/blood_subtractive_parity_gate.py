# wiring-exempt: reason=Exorcise P4-C disjoint lane (#3613) owns blood_subtractive_parity_gate.py; CI workflow and sovereign/__init__.py wiring queued in post-merge integration wave expiry=2027-03-31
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
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

SCHEMA_VERSION = "BloodSubtractiveParityReceiptV1"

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
        raise ValueError("Manifest root must be a JSON object or list")

    declarations: list[BloodParityCutoverDeclaration] = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"Declaration at index {idx} must be a JSON object")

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
            raise ValueError(f"Declaration '{crate_name}' field 'facade_mode' must be a boolean")

        max_facade_loc = entry.get("max_facade_loc", 80)
        if isinstance(max_facade_loc, bool) or not isinstance(max_facade_loc, int) or max_facade_loc < 0:
            raise ValueError(
                f"Declaration '{crate_name}' field 'max_facade_loc' must be a non-negative integer"
            )

        notes = entry.get("notes", "")
        if not isinstance(notes, str):
            raise ValueError(f"Declaration '{crate_name}' field 'notes' must be a string")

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


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail-closed subtractive parity gate for Blood cutover PRs."
    )
    parser.add_argument("--repo-root", default=".", help="Path to git repository root.")
    parser.add_argument("--base-ref", required=True, help="Base git ref for comparison.")
    parser.add_argument("--head-ref", default="HEAD", help="Head git ref for comparison.")
    parser.add_argument("--manifest", default=None, help="Path to JSON parity manifest.")
    parser.add_argument("--json-out", default=None, help="Optional path to write JSON receipt.")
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
