"""Fast crate-scoped Blood verification cell for the Phase-4 semantic gate.

Pure stdlib + sibling phase4_cells helpers. Runs static conflict-marker and
balanced-delimiter scans plus crate-scoped ``blood check`` and ``blood test``
(<8s target, zero ``pytest``) for changed ``.blood`` files.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
from typing import Any, Callable, Sequence

from fractalpus.autopilot.phase4_cells._shared import (
    SemanticViolation,
    _facade_attr,
    _norm_rel,
    _run_cmd,
)
from fractalpus.autopilot.phase4_cells.syntax_scanners import (
    _check_conflict_markers,
    _scan_balanced_delimiters,
)


def _resolve_blood_bin(blood_bin: Path | str | None = None) -> str | None:
    """Resolve the local ``blood`` compiler executable if installed."""
    if blood_bin is not None:
        candidate = Path(blood_bin)
        return str(candidate) if candidate.is_file() else None
    env_bin = os.environ.get("FRACTALPUS_BLOOD_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    found = shutil.which("blood")
    return found if found else None


def _discover_blood_crates(repo_root: Path, blood_files: Sequence[str]) -> list[Path]:
    """Map changed ``.blood`` paths to their nearest enclosing ``package.blood`` crate dirs."""
    root_resolved = repo_root.resolve()
    crates: dict[str, Path] = {}
    for raw in blood_files:
        norm = _norm_rel(raw)
        if not norm or not norm.endswith(".blood"):
            continue
        cur = (root_resolved / norm).parent
        while True:
            if (cur / "package.blood").is_file():
                crates[str(cur)] = cur
                break
            if cur == root_resolved or cur.parent == cur:
                break
            try:
                cur.relative_to(root_resolved)
            except ValueError:
                break
            cur = cur.parent
    return [crates[k] for k in sorted(crates)]


def verify_blood_cone(
    repo_root: Path,
    blood_files: Sequence[str],
    *,
    command_runner: Callable[..., Any] | None = None,
    blood_bin: Path | str | None = None,
    run_tests: bool = True,
    timeout_s: float = 8.0,
) -> tuple[list[SemanticViolation], list[SemanticViolation], dict[str, Any]]:
    """Verify ``.blood`` files with static checks + fast crate-scoped ``blood check/test``."""
    stage1: list[SemanticViolation] = []
    stage2: list[SemanticViolation] = []
    norm_files = sorted({_norm_rel(f) for f in blood_files if _norm_rel(f).endswith(".blood")})
    existing_files = [f for f in norm_files if (repo_root / f).is_file()]
    deleted_files = [f for f in norm_files if f not in existing_files]

    for rel in existing_files:
        src = (repo_root / rel).read_text(encoding="utf-8", errors="replace")
        cm_viols = _check_conflict_markers(rel, src)
        if cm_viols:
            stage1.extend(cm_viols)
            continue
        delim_viols = _scan_balanced_delimiters(rel, src, lang="rust")
        if delim_viols:
            stage1.extend(delim_viols)

    # Discover crates across ALL changed .blood paths (including deletions inside existing crates).
    crates = _discover_blood_crates(repo_root, norm_files)
    resolved_bin = _resolve_blood_bin(blood_bin)
    checks_run: list[str] = []
    crates_checked: list[str] = []
    per_cmd_timeout = max(1.0, float(timeout_s))
    run_cmd_fn = _facade_attr("_run_cmd", _run_cmd)

    if not stage1 and crates and (command_runner is not None or resolved_bin is not None):
        blood_exe = resolved_bin or "blood"
        for crate_dir in crates:
            try:
                rel_crate = crate_dir.relative_to(repo_root.resolve()).as_posix()
            except ValueError:
                rel_crate = crate_dir.name
            crates_checked.append(rel_crate)

            checks_run.append("blood_check")
            rc, out, err = run_cmd_fn(
                [blood_exe, "check"],
                crate_dir,
                timeout_s=per_cmd_timeout,
                command_runner=command_runner,
            )
            if rc != 0:
                detail = (out or err or f"blood check exited {rc}").strip()
                stage2.append(
                    SemanticViolation(
                        stage="blood_check",
                        severity="ERROR",
                        file_path=f"{rel_crate}/package.blood",
                        symbol=None,
                        message=f"Crate blood check failed (rc={rc}): {detail[:500]}",
                    )
                )
                continue

            if run_tests:
                checks_run.append("blood_test")
                rc_t, out_t, err_t = run_cmd_fn(
                    [blood_exe, "test"],
                    crate_dir,
                    timeout_s=per_cmd_timeout,
                    command_runner=command_runner,
                )
                if rc_t != 0:
                    detail_t = (out_t or err_t or f"blood test exited {rc_t}").strip()
                    stage2.append(
                        SemanticViolation(
                            stage="blood_test",
                            severity="ERROR",
                            file_path=f"{rel_crate}/package.blood",
                            symbol=None,
                            message=f"Crate blood test failed (rc={rc_t}): {detail_t[:500]}",
                        )
                    )

    info: dict[str, Any] = {
        "ok": len(stage1) == 0 and len(stage2) == 0,
        "blood_files": norm_files,
        "deleted_blood_files": deleted_files,
        "blood_available": resolved_bin is not None or command_runner is not None,
        "crates_checked": crates_checked,
        "checks_run": checks_run,
        "violations": len(stage1) + len(stage2),
    }
    return stage1, stage2, info


def _verify_blood_cone(
    repo_root: Path,
    blood_files: Sequence[str],
    *,
    command_runner: Callable[..., Any] | None = None,
    blood_bin: Path | str | None = None,
    run_tests: bool = True,
    timeout_s: float = 8.0,
) -> tuple[list[SemanticViolation], list[SemanticViolation], dict[str, Any]]:
    """Internal compatibility alias for ``verify_blood_cone``."""
    return verify_blood_cone(
        repo_root,
        blood_files,
        command_runner=command_runner,
        blood_bin=blood_bin,
        run_tests=run_tests,
        timeout_s=timeout_s,
    )


__all__ = [
    "_discover_blood_crates",
    "_resolve_blood_bin",
    "_verify_blood_cone",
    "verify_blood_cone",
]
