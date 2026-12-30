"""Post-wave Stage 2 routing calibration and Stage 3 worktree/blood pruning."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

from ._common import (
    SCHEMA_VERSION,
    _atomic_write_json,
    _facade,
    _iter_jsonl_safe,
    _read_json_safe,
    _sha256_canonical,
    _utc_now_iso,
)
from .post_wave_stage1 import (
    _POST_WAVE_GEARS,
    _is_live_post_wave_input,
)


def _extract_outcome_bool(row: Mapping[str, Any]) -> bool | None:
    for key in (
        "passed",
        "pass_at_1",
        "first_pass_ci",
        "verified_pass",
        "first_pass_merge",
        "ci_passed",
    ):
        val = row.get(key)
        if isinstance(val, bool):
            return val
    outcome = row.get("outcome")
    if isinstance(outcome, bool):
        return outcome
    if isinstance(outcome, str):
        low = outcome.strip().lower()
        if low in {"pass", "passed", "ok", "success", "succeeded", "merged"}:
            return True
        if low in {"fail", "failed", "error", "rejected"}:
            return False
    return None


def _extract_predicted_prob(row: Mapping[str, Any]) -> float | None:
    for key in ("predicted_pass_prob", "posterior_mean", "p_pred", "confidence"):
        val = row.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            fval = float(val)
            if 0.0 <= fval <= 1.0:
                return fval
    return None


def _stage2_routing_calibration(
    ops_path: Path,
    *,
    wave_id: str,
    dry_run: bool,
) -> dict[str, Any]:
    t0 = _facade("time", time).perf_counter()
    from fractalpus.routing.thompson_bandit import ContextualThompsonBandit

    bandit = ContextualThompsonBandit.from_ops_dir(ops_path)
    selection = bandit.recommend_calibrated_gear(
        level="worker",
        role="worker",
        complexity_bucket="medium",
        seed=42,
    )

    stats: dict[str, dict[str, Any]] = {
        g: {
            "alpha": 2.0,
            "beta": 1.0,
            "observations": 0,
            "brier_sum": 0.0,
            "cost_n": 0,
            "cost_mean": 0.0,
            "cost_m2": 0.0,
            "lat_n": 0,
            "lat_mean": 0.0,
            "lat_m2": 0.0,
        }
        for g in _facade("_POST_WAVE_GEARS", _POST_WAVE_GEARS)
    }

    outcome_files = [
        ops_path / "routing_ledger.jsonl",
        ops_path / "tier_outcomes.jsonl",
        ops_path / "role_outcomes.jsonl",
        ops_path / "specialization" / "role_outcomes.jsonl",
    ]

    samples_ingested = 0
    total_brier_sum = 0.0
    clean_traces: list[dict[str, str]] = []

    for path in outcome_files:
        for row in _facade("_iter_jsonl_safe", _iter_jsonl_safe)(path):
            if not _facade("_is_live_post_wave_input", _is_live_post_wave_input)(row):
                continue
            raw_gear = row.get("gear") or row.get("selected_gear") or row.get("active_gear")
            gear = str(raw_gear or "").strip().lower()
            if gear not in stats:
                continue
            passed = _facade("_extract_outcome_bool", _extract_outcome_bool)(row)
            if passed is None:
                continue

            st = stats[gear]
            y = 1.0 if passed else 0.0
            p_pred = _facade("_extract_predicted_prob", _extract_predicted_prob)(row)
            if p_pred is None:
                p_pred = st["alpha"] / (st["alpha"] + st["beta"])
            sq_err = (p_pred - y) ** 2
            st["brier_sum"] += sq_err
            total_brier_sum += sq_err
            st["observations"] += 1
            samples_ingested += 1

            if passed:
                st["alpha"] += 1.0
                clean_traces.append(
                    {
                        "tool_name": gear,
                        "command_skeleton": str(row.get("command") or ""),
                    }
                )
            else:
                st["beta"] += 1.0

            raw_cost = row.get("cost_usd") or row.get("token_cost_usd") or row.get("actual_usd")
            if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
                cval = float(raw_cost)
                st["cost_n"] += 1
                delta = cval - st["cost_mean"]
                st["cost_mean"] += delta / st["cost_n"]
                st["cost_m2"] += delta * (cval - st["cost_mean"])

            raw_lat = row.get("latency_s") or row.get("latency_sec") or row.get("wall_seconds")
            if isinstance(raw_lat, (int, float)) and not isinstance(raw_lat, bool):
                lval = float(raw_lat)
                st["lat_n"] += 1
                delta = lval - st["lat_mean"]
                st["lat_mean"] += delta / st["lat_n"]
                st["lat_m2"] += delta * (lval - st["lat_mean"])

    overall_brier_score = (
        round(total_brier_sum / samples_ingested, 6) if samples_ingested > 0 else None
    )
    per_gear_brier: dict[str, float | None] = {}
    gear_posteriors: dict[str, dict[str, Any]] = {}
    for g in _facade("_POST_WAVE_GEARS", _POST_WAVE_GEARS):
        st = stats[g]
        obs = st["observations"]
        per_gear_brier[g] = round(st["brier_sum"] / obs, 6) if obs > 0 else None
        gear_posteriors[g] = {
            "alpha": round(st["alpha"], 6),
            "beta": round(st["beta"], 6),
            "posterior_mean": round(st["alpha"] / (st["alpha"] + st["beta"]), 6),
            "observations": obs,
            "brier_score": per_gear_brier[g],
            "mean_cost_usd": round(st["cost_mean"], 6) if st["cost_n"] > 0 else None,
            "mean_latency_s": round(st["lat_mean"], 6) if st["lat_n"] > 0 else None,
        }

    posteriors_path = ops_path / "consolidation" / "routing_posteriors.json"
    written = False
    if not dry_run:
        payload: dict[str, Any] = {
            "schema_version": _facade("SCHEMA_VERSION", SCHEMA_VERSION),
            "wave_id": str(wave_id),
            "evaluated_utc": _facade("_utc_now_iso", _utc_now_iso)(),
            "samples_ingested": samples_ingested,
            "overall_brier_score": overall_brier_score,
            "per_gear_brier": per_gear_brier,
            "gear_posteriors": gear_posteriors,
            "recommended_gear": selection.selected_gear,
        }
        payload["receipt_sha256"] = _facade("_sha256_canonical", _sha256_canonical)(payload)
        _facade("_atomic_write_json", _atomic_write_json)(posteriors_path, payload)
        written = True

    import argparse

    from fractalpus.graveyard_cells.cli import build_parser
    from fractalpus.graveyard_cells.index_compiler import (
        compile_graveyard_index,
        query_active_scars,
    )
    from fractalpus.graveyard_cells.promotion import check_self_corpus_tolerance

    gy_path = ops_path / "graveyard.jsonl"
    idx_path = ops_path / "graveyard_scars_index.json"
    index_summary: dict[str, Any] | None = None
    active_scars: list[dict[str, Any]] = []
    try:
        if gy_path.is_file() and not dry_run:
            index_summary = compile_graveyard_index(
                ops_path.parent,
                graveyard_path=gy_path,
                index_path=idx_path,
            )
        if gy_path.is_file():
            active_scars = query_active_scars(
                ops_path.parent,
                limit=5,
                graveyard_path=gy_path,
            )
    except (OSError, ValueError):
        pass

    accepted_count = 0
    rejected_count = 0
    for scar in active_scars:
        tol = check_self_corpus_tolerance(scar, clean_traces)
        if tol.get("accepted"):
            accepted_count += 1
        else:
            rejected_count += 1

    gy_parser = build_parser(prog="graveyard_graph")
    subcmds: set[str] = set()
    for action in gy_parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subcmds.update(action.choices.keys())
    sorted_cmds = sorted(subcmds)

    elapsed_ms = max(0.001, round((_facade("time", time).perf_counter() - t0) * 1000.0, 3))
    return {
        "status": "ok",
        "elapsed_ms": elapsed_ms,
        "samples_ingested": samples_ingested,
        "overall_brier_score": overall_brier_score,
        "per_gear_brier": per_gear_brier,
        "gear_posteriors": gear_posteriors,
        "recommended_gear": selection.selected_gear,
        "posteriors_path": str(posteriors_path),
        "written": written,
        "graveyard_active_scars": {
            "active_count": len(active_scars),
            "index_refreshed": bool(index_summary is not None),
            "index_active_count": (
                int(index_summary.get("active_count", len(active_scars)))
                if index_summary is not None
                else len(active_scars)
            ),
        },
        "graveyard_tolerance": {
            "checked_count": len(active_scars),
            "accepted_count": accepted_count,
            "rejected_count": rejected_count,
        },
        "graveyard_cli_commands": sorted_cmds,
    }


def _parse_worktree_porcelain(output: str) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            if current:
                blocks.append(current)
                current = {}
            continue
        if line.startswith("worktree "):
            if current:
                blocks.append(current)
            current = {
                "worktree": line[len("worktree ") :].strip(),
                "HEAD": "",
                "branch": "",
                "bare": False,
                "detached": False,
                "locked": False,
                "prunable": False,
            }
        elif line.startswith("HEAD "):
            current["HEAD"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            current["branch"] = line[len("branch ") :].strip()
        elif line == "bare":
            current["bare"] = True
        elif line == "detached":
            current["detached"] = True
        elif line == "locked" or line.startswith("locked "):
            current["locked"] = True
        elif line == "prunable" or line.startswith("prunable "):
            current["prunable"] = True
    if current:
        blocks.append(current)
    return blocks


def _retired_wave_worktrees(shifts_dir: Path, wave_id: str) -> dict[tuple[Path, str], Path]:
    """Require a supervisor retirement stamp bound to this wave, path and branch."""
    if not wave_id.strip():
        return {}
    retired: dict[tuple[Path, str], Path] = {}
    protected_paths: set[Path] = set()
    protected_branches: set[str] = set()
    for card_path in shifts_dir.glob("*.json"):
        card = _facade("_read_json_safe", _read_json_safe)(card_path)
        if not isinstance(card, dict) or card_path.is_symlink():
            return {}  # An unreadable binding may protect an active worktree.
        branch = str(card.get("branch") or "").removeprefix("refs/heads/")
        paths = [
            Path(value) for value in (card.get("worktree_path"), card.get("workspace_root"))
            if isinstance(value, str) and value.strip()
        ]
        if (
            card.get("retired") is True
            and card.get("active") is False
            and card.get("status") == "retired"
            and card.get("wave_id") == wave_id
            and branch and paths and paths[0].is_absolute()
        ):
            retired[paths[0].resolve(), branch] = card_path
        else:
            protected_paths.update((card_path.parent / path).resolve() for path in paths)
            protected_branches.add(branch)
    return {
        (path, branch): card for (path, branch), card in retired.items()
        if path not in protected_paths and branch not in protected_branches
    }


def _stage3_worktree_and_blood_prune(
    repo_path: Path,
    *,
    ops_path: Path,
    wave_id: str,
    dry_run: bool,
    blood_bin: Path | str | None,
    deadline: float,
) -> dict[str, Any]:
    t0 = _facade("time", time).perf_counter()
    errors: list[str] = []
    pruned_worktrees: list[str] = []
    would_prune_worktrees: list[str] = []
    preserved_worktrees: list[dict[str, str]] = []
    worktrees_scanned = 0

    def _rem(cap: float = 15.0) -> float:
        return max(0.5, min(cap, deadline - _facade("time", time).monotonic()))

    repo_resolved = repo_path.resolve()
    list_proc = _facade("subprocess", subprocess).run(
        ["git", "-C", str(repo_path), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        timeout=_rem(10.0),
        check=False,
        **_facade("windows_silent_subprocess_kwargs", windows_silent_subprocess_kwargs)(),
    )
    if list_proc.returncode != 0:
        errors.append(f"git worktree list failed: {list_proc.stderr.strip()}")
        blocks: list[dict[str, Any]] = []
    else:
        blocks = _facade("_parse_worktree_porcelain", _parse_worktree_porcelain)(list_proc.stdout)

    shifts_dir = ops_path / "shifts"
    retired = _facade("_retired_wave_worktrees", _retired_wave_worktrees)(shifts_dir, wave_id) if blocks else {}
    has_main_ref = False
    if retired and (deadline - _facade("time", time).monotonic()) > 0.0:
        main_ref_proc = _facade("subprocess", subprocess).run(
            ["git", "-C", str(repo_path), "show-ref", "--verify", "--quiet", "refs/heads/main"],
            capture_output=True,
            text=True,
            timeout=_rem(5.0),
            check=False,
            **_facade("windows_silent_subprocess_kwargs", windows_silent_subprocess_kwargs)(),
        )
        has_main_ref = main_ref_proc.returncode == 0
        if main_ref_proc.returncode not in (0, 1):
            errors.append(f"git show-ref failed: {main_ref_proc.stderr.strip()}")
            retired.clear()

    for block in blocks:
        worktrees_scanned += 1
        wt_str = str(block.get("worktree") or "")
        wt_path = Path(wt_str)
        wt_resolved = wt_path.resolve()

        branch = str(block.get("branch") or "")
        if worktrees_scanned == 1 or wt_resolved == repo_resolved:
            preserved_worktrees.append({"path": wt_str, "reason": "main_repo_root"})
            continue
        if block.get("bare"):
            preserved_worktrees.append({"path": wt_str, "reason": "bare"})
            continue
        if block.get("locked"):
            preserved_worktrees.append({"path": wt_str, "reason": "locked"})
            continue
        if branch in {"refs/heads/main", "refs/heads/master"}:
            preserved_worktrees.append({"path": wt_str, "reason": "protected_branch"})
            continue
        if not wt_path.exists():
            preserved_worktrees.append({"path": wt_str, "reason": "missing_path"})
            continue
        binding = (wt_resolved, branch.removeprefix("refs/heads/"))
        if (
            wt_path.is_symlink()
            or not branch.startswith("refs/heads/")
            or binding not in retired
        ):
            preserved_worktrees.append({"path": wt_str, "reason": "not_retired_for_wave"})
            continue

        if (deadline - _facade("time", time).monotonic()) <= 0.0:
            preserved_worktrees.append({"path": wt_str, "reason": "budget_exhausted"})
            continue

        status_proc = _facade("subprocess", subprocess).run(
            ["git", "-C", wt_str, "status", "--porcelain=v2", "--branch"],
            capture_output=True,
            text=True,
            timeout=_rem(10.0),
            check=False,
            **_facade("windows_silent_subprocess_kwargs", windows_silent_subprocess_kwargs)(),
        )
        status_lines = status_proc.stdout.splitlines()
        if status_proc.returncode != 0 or any(not line.startswith("# ") for line in status_lines):
            if status_proc.returncode != 0:
                errors.append(f"git status failed for {wt_str}: {status_proc.stderr.strip()}")
            preserved_worktrees.append({"path": wt_str, "reason": "dirty_or_status_failed"})
            continue

        wt_head = str(block.get("HEAD") or "").strip()
        if f"# branch.oid {wt_head}" not in status_lines or f"# branch.head {binding[1]}" not in status_lines:
            preserved_worktrees.append({"path": wt_str, "reason": "checkout_changed"})
            continue

        anc_head = _facade("subprocess", subprocess).run(
            ["git", "-C", str(repo_path), "merge-base", "--is-ancestor", wt_head, "HEAD"],
            capture_output=True,
            text=True,
            timeout=_rem(10.0),
            check=False,
            **_facade("windows_silent_subprocess_kwargs", windows_silent_subprocess_kwargs)(),
        )
        is_merged = anc_head.returncode == 0
        if anc_head.returncode not in (0, 1):
            errors.append(f"git merge-base failed for {wt_str}: {anc_head.stderr.strip()}")
        elif not is_merged and has_main_ref and (deadline - _facade("time", time).monotonic()) > 0.0:
            anc_main = _facade("subprocess", subprocess).run(
                ["git", "-C", str(repo_path), "merge-base", "--is-ancestor", wt_head, "refs/heads/main"],
                capture_output=True,
                text=True,
                timeout=_rem(10.0),
                check=False,
                **_facade("windows_silent_subprocess_kwargs", windows_silent_subprocess_kwargs)(),
            )
            is_merged = anc_main.returncode == 0
            if anc_main.returncode not in (0, 1):
                errors.append(f"git merge-base failed for {wt_str}: {anc_main.stderr.strip()}")

        if not is_merged:
            preserved_worktrees.append({"path": wt_str, "reason": "unmerged_commits"})
            continue

        if dry_run:
            would_prune_worktrees.append(wt_str)
        else:
            from fractalpus.bus_io import file_lock

            # The supervisor may have reassigned or reactivated the checkout
            # during the Git checks. Recheck under the supervisor's card lock.
            card = retired[binding]
            with file_lock(card, timeout_s=_rem(), stale_s=60.0):
                if _facade("_retired_wave_worktrees", _retired_wave_worktrees)(shifts_dir, wave_id).get(binding) != card:
                    preserved_worktrees.append({"path": wt_str, "reason": "ownership_changed"})
                    continue
                rm_proc = _facade("subprocess", subprocess).run(
                    ["git", "-C", str(repo_path), "worktree", "remove", wt_str],
                    capture_output=True,
                    text=True,
                    timeout=_rem(15.0),
                    check=False,
                    **_facade("windows_silent_subprocess_kwargs", windows_silent_subprocess_kwargs)(),
                )
            if rm_proc.returncode == 0:
                pruned_worktrees.append(wt_str)
            else:
                errors.append(f"worktree remove failed for {wt_str}: {rm_proc.stderr.strip()}")
                preserved_worktrees.append({"path": wt_str, "reason": "remove_failed"})

    # Never run repository-wide 'worktree prune' on unrelated registrations.
    git_prune_ok = not dry_run and not errors

    # Resolve blood binary
    resolved_blood: Path | None = None
    if blood_bin is not None:
        bp = Path(blood_bin)
        if bp.is_file():
            resolved_blood = bp
    else:
        env_blood = _facade("os", os).environ.get("FRACTALPUS_BLOOD_BIN")
        if env_blood and Path(env_blood).is_file():
            resolved_blood = Path(env_blood)
        else:
            which_blood = _facade("shutil", shutil).which("blood")
            if which_blood and Path(which_blood).is_file():
                resolved_blood = Path(which_blood)

    if errors:
        blood_cache_prune: dict[str, Any] = {"skipped": True, "reason": "git_error"}
    elif resolved_blood is None:
        blood_cache_prune = {"blood_present": False, "skipped": True}
    elif dry_run:
        blood_cache_prune = {
            "blood_present": True,
            "blood_bin": str(resolved_blood),
            "dry_run": True,
            "skipped": True,
        }
    elif (deadline - _facade("time", time).monotonic()) <= 0.0:
        blood_cache_prune = {
            "blood_present": True,
            "blood_bin": str(resolved_blood),
            "skipped": True,
            "reason": "budget_exhausted",
        }
    else:
        bproc = _facade("subprocess", subprocess).run(
            [str(resolved_blood), "cache", "prune"],
            capture_output=True,
            text=True,
            timeout=_rem(15.0),
            check=False,
            **_facade("windows_silent_subprocess_kwargs", windows_silent_subprocess_kwargs)(),
        )
        blood_cache_prune = {
            "blood_present": True,
            "blood_bin": str(resolved_blood),
            "returncode": int(bproc.returncode),
            "stdout": bproc.stdout,
            "stderr": bproc.stderr,
            "ok": bproc.returncode == 0,
        }
        if bproc.returncode != 0:
            errors.append(f"blood cache prune failed: {bproc.stderr.strip()}")

    elapsed_ms = max(0.001, round((_facade("time", time).perf_counter() - t0) * 1000.0, 3))
    return {
        "status": "error" if errors else "ok",
        "elapsed_ms": elapsed_ms,
        "worktrees_scanned": worktrees_scanned,
        "pruned_worktrees": pruned_worktrees,
        "would_prune_worktrees": would_prune_worktrees,
        "preserved_worktrees": preserved_worktrees,
        "git_prune_ok": git_prune_ok,
        "blood_cache_prune": blood_cache_prune,
        "errors": errors,
    }
