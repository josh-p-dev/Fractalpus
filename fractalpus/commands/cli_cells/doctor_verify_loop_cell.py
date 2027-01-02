"""Bounded closed-loop ``diagnose -> repair -> re-diagnose`` self-healing cell.

Powers ``fractalpus doctor-verify``. Composes existing read-only diagnosis and
safe repair helpers from ``fractalpus.doctor_repair`` without modifying
``doctor_fix_cell.py`` or ``doctor_cmd.py``.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus.doctor_repair import run_self_repair

DiagnoseFn = Callable[[Path], int]
RepairFn = Callable[[Path, bool], list[str]]


def _default_diagnose(repo_dir: Path) -> int:
    """Count current faults in ``repo_dir`` using read-only self-repair scan."""
    receipt = run_self_repair(repo_dir, dry_run=True)
    return int(receipt.before_fault_count)


def _default_repair(repo_dir: Path, dry_run: bool) -> list[str]:
    """Execute one repair (or dry-run plan) pass and return action labels."""
    receipt = run_self_repair(repo_dir, dry_run=dry_run, yes=True)
    actions: list[str] = []
    prefix = "planned" if dry_run else "repaired"
    for item in receipt.repaired:
        if not isinstance(item, dict):
            continue
        action = str(item.get("action") or "repair")
        code = str(item.get("code") or "")
        path = str(item.get("path") or "")
        parts = [prefix, action]
        if code:
            parts.append(code)
        if path:
            parts.append(path)
        actions.append(":".join(parts))
    return actions


def run_doctor_verify_loop(
    repo_dir: Path,
    *,
    fix: bool = False,
    dry_run: bool = False,
    max_passes: int = 5,
    diagnose_fn: DiagnoseFn | None = None,
    repair_fn: RepairFn | None = None,
) -> dict[str, Any]:
    """Run the bounded closed-loop ``doctor-verify`` self-healing engine.

    Parameters
    ----------
    repo_dir:
        Repository root to diagnose and optionally repair.
    fix:
        When ``True`` (and ``dry_run`` is ``False``), apply safe repairs and
        re-diagnose until convergence, stagnation, or ``max_passes``.
    dry_run:
        When ``True``, perform zero disk mutations across all passes and
        record planned actions only.
    max_passes:
        Explicit positive pass bound requested by the caller.
    diagnose_fn:
        Optional injectable ``(repo_dir) -> fault_count`` probe.
    repair_fn:
        Optional injectable ``(repo_dir, dry_run) -> list[str]`` repair step.

    Returns
    -------
    dict[str, Any]
        Honest per-pass receipt with keys:
        ``ok``, ``converged``, ``stop_reason``, ``before_fault_count``,
        ``after_fault_count``, ``pass_history``, ``dry_run``, ``elapsed_ms``.
    """
    if max_passes < 1:
        raise ValueError(f"max_passes must be >= 1, got {max_passes}")

    t_start = time.perf_counter()
    resolved_repo = Path(repo_dir).expanduser().resolve()
    diagnose = diagnose_fn if diagnose_fn is not None else _default_diagnose
    repair = repair_fn if repair_fn is not None else _default_repair

    pass_history: list[dict[str, Any]] = []
    converged = False
    stop_reason = "max_passes"

    if dry_run:
        before_faults = int(diagnose(resolved_repo))
        planned_actions = list(repair(resolved_repo, True)) if (fix and before_faults > 0) else []
        pass_history.append(
            {
                "pass_index": 1,
                "before_faults": before_faults,
                "after_faults": before_faults,
                "actions_applied": planned_actions,
            }
        )
        converged = before_faults == 0
        stop_reason = "converged" if converged else "dry_run"
    elif not fix:
        before_faults = int(diagnose(resolved_repo))
        pass_history.append(
            {
                "pass_index": 1,
                "before_faults": before_faults,
                "after_faults": before_faults,
                "actions_applied": [],
            }
        )
        converged = before_faults == 0
        stop_reason = "converged" if converged else "diagnose_only"
    else:
        for pass_index in range(1, max_passes + 1):
            before_faults = int(diagnose(resolved_repo))
            if before_faults == 0:
                pass_history.append(
                    {
                        "pass_index": pass_index,
                        "before_faults": 0,
                        "after_faults": 0,
                        "actions_applied": [],
                    }
                )
                converged = True
                stop_reason = "converged"
                break

            actions_applied = list(repair(resolved_repo, False))
            after_faults = int(diagnose(resolved_repo))
            pass_history.append(
                {
                    "pass_index": pass_index,
                    "before_faults": before_faults,
                    "after_faults": after_faults,
                    "actions_applied": actions_applied,
                }
            )

            if after_faults == 0:
                converged = True
                stop_reason = "converged"
                break

            if after_faults >= before_faults:
                converged = False
                stop_reason = "stagnated"
                break
        else:
            converged = False
            stop_reason = "max_passes"

    before_fault_count = pass_history[0]["before_faults"] if pass_history else 0
    after_fault_count = pass_history[-1]["after_faults"] if pass_history else 0
    ok = converged or dry_run
    elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 3)

    return {
        "ok": ok,
        "converged": converged,
        "stop_reason": stop_reason,
        "before_fault_count": before_fault_count,
        "after_fault_count": after_fault_count,
        "pass_history": pass_history,
        "dry_run": dry_run,
        "elapsed_ms": elapsed_ms,
    }


def format_doctor_verify_human(receipt: dict[str, Any]) -> str:
    """Format a ``doctor-verify`` receipt dict as a crisp plain-English summary."""
    mode = "dry-run" if receipt.get("dry_run") else "apply"
    stop_reason = str(receipt.get("stop_reason") or "unknown")
    before = int(receipt.get("before_fault_count") or 0)
    after = int(receipt.get("after_fault_count") or 0)
    converged = bool(receipt.get("converged", False))
    elapsed_ms = float(receipt.get("elapsed_ms") or 0.0)
    passes = list(receipt.get("pass_history") or [])

    lines = [
        (
            f"doctor-verify [{mode}] stop_reason={stop_reason} "
            f"converged={converged} faults={before}->{after} "
            f"passes={len(passes)} elapsed_ms={elapsed_ms:.3f}"
        )
    ]
    for entry in passes:
        if not isinstance(entry, dict):
            continue
        idx = int(entry.get("pass_index") or 0)
        p_before = int(entry.get("before_faults") or 0)
        p_after = int(entry.get("after_faults") or 0)
        actions = list(entry.get("actions_applied") or [])
        lines.append(
            f"  pass {idx}: faults {p_before} -> {p_after} | actions={len(actions)}"
        )
        for act in actions:
            lines.append(f"    - {act}")
    return "\n".join(lines)
