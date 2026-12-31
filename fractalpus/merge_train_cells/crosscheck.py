"""Behavioral crosscheck evaluation, leak counting, and routing ledger helpers for merge_train."""
from __future__ import annotations

import itertools
import json
import math
import re
import time
from pathlib import Path
from typing import Any, Sequence

from ._common import (
    _facade_attr,
    _load_sibling_module,
    _resolve_scripts_dir,
    _utc_now_iso,
)
from .git_exec import _run_git
from .policy_config import resolve_jev_live_config

__all__ = [
    "_ALLOWED_RANKING_FALLBACK_REASONS",
    "_SAFE_FALLBACK_REASON_RE",
    "_FALLBACK_SECRET_MARKERS",
    "_count_leaks",
    "evaluate_crosscheck_gate",
    "_sanitize_ranking_fallback_reason",
    "_append_routing_ledger_receipt",
    "_run_behavioral_crosscheck",
]


def _count_leaks(repo_root: Path, wt_prefix: str, ref_prefix: str) -> tuple[int, int]:
    """Count any remaining worktrees or refs belonging to this merge train run."""
    run_git = _facade_attr("_run_git", _run_git)
    wt_proc = run_git(["worktree", "list", "--porcelain"], cwd=repo_root, check=False)
    leaked_wt = 0
    if wt_proc.returncode == 0:
        norm_prefix = wt_prefix.replace("\\", "/").rstrip("/").lower()
        prefix_name = norm_prefix.rsplit("/", 1)[-1]
        for line in wt_proc.stdout.splitlines():
            if line.startswith("worktree "):
                wt_str = line[len("worktree "):].strip().replace("\\", "/").rstrip("/").lower()
                wt_name = wt_str.rsplit("/", 1)[-1]
                if wt_name == prefix_name or wt_name.startswith(f"{prefix_name}_"):
                    leaked_wt += 1

    ref_proc = run_git(["for-each-ref", "--format=%(refname)", "refs/heads/_train/"], cwd=repo_root, check=False)
    leaked_refs = 0
    if ref_proc.returncode == 0:
        norm_ref_prefix = ref_prefix.strip().lstrip("/")
        if norm_ref_prefix.startswith("refs/heads/"):
            full_prefix = f"{norm_ref_prefix}_"
        else:
            full_prefix = f"refs/heads/{norm_ref_prefix}_"
        leaked_refs = len([
            ln for ln in ref_proc.stdout.splitlines()
            if ln.strip().startswith(full_prefix)
        ])
    return leaked_wt, leaked_refs


def _has_non_finite(value: Any) -> bool:
    """Return True if value contains any NaN or Inf float recursively."""
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, dict):
        return any(_has_non_finite(k) or _has_non_finite(v) for k, v in value.items())
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(_has_non_finite(item) for item in value)
    return False


def evaluate_crosscheck_gate(
    crosscheck_result: dict[str, Any],
    *,
    policy: str = "advisory",
) -> tuple[bool, str | None]:
    """Evaluate a behavioral crosscheck result under the configured policy."""
    if not isinstance(crosscheck_result, dict):
        return (False, "invalid_crosscheck_result_type")
    if _has_non_finite(crosscheck_result):
        return (False, "non_finite_crosscheck_value")
    if policy == "advisory":
        return (True, None)
    verdict = crosscheck_result.get("verdict")
    if policy == "gate":
        if verdict != "no_interaction_in_probes":
            return (False, f"behavioral crosscheck failed under gate policy: verdict={verdict}")
        return (True, None)
    if policy == "gate_p0":
        if (
            crosscheck_result.get("p0_conflict") is True
            or crosscheck_result.get("interaction_detected") is True
        ):
            return (False, f"behavioral crosscheck failed under gate_p0 policy: verdict={verdict}")
        blocking_verdicts = {
            "interaction_detected",
            "interaction_found",
            "conflict",
            "p0_conflict",
            "failed",
            "error",
            "timeout",
        }
        if verdict in blocking_verdicts:
            return (False, f"behavioral crosscheck failed under gate_p0 policy: verdict={verdict}")
        allowed_verdicts = {
            "no_interaction_in_probes",
            "skipped",
            "no_probes",
            "inconclusive",
            "branch_already_broken",
        }
        if verdict in allowed_verdicts:
            return (True, None)
        return (False, f"behavioral crosscheck failed under gate_p0 policy: verdict={verdict}")
    return (False, "unknown_crosscheck_policy")


_ALLOWED_RANKING_FALLBACK_REASONS: frozenset[str] = frozenset({
    "single_branch_or_empty",
    "no_probes",
    "module_unavailable",
    "jev_unconfigured_offline",
    "jev_transport_unavailable",
    "jev_transport_error",
    "jev_transport_timeout",
    "jev_type_error",
    "ranking_fallback",
})
_SAFE_FALLBACK_REASON_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_FALLBACK_SECRET_MARKERS: tuple[str, ...] = ("key", "token", "secret", "bearer", "password")


def _sanitize_ranking_fallback_reason(
    reason: Any, *, default: str = "ranking_fallback"
) -> str | None:
    if reason is None:
        return None
    if isinstance(reason, str):
        cleaned = reason.strip()
        if not cleaned:
            return default
        if cleaned in _ALLOWED_RANKING_FALLBACK_REASONS:
            return cleaned
        lowered = cleaned.lower()
        if _SAFE_FALLBACK_REASON_RE.match(cleaned) and not any(
            marker in lowered for marker in _FALLBACK_SECRET_MARKERS
        ):
            return cleaned
    return default


def _append_routing_ledger_receipt(repo_root: Path, entry: dict[str, Any]) -> None:
    """Append a single JSONL routing telemetry receipt (strictly fail-open)."""
    try:
        ledger_path = repo_root / ".ops" / "routing_ledger.jsonl"
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(entry, sort_keys=True, allow_nan=False) + "\n"
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(payload)
    except Exception:
        return


def _run_behavioral_crosscheck(
    *,
    base: str,
    branches: Sequence[str],
    test_cmd: str,
    crosscheck_cmd: str | None,
    crosscheck_policy: str,
    repo_root: Path,
    worktree_root: Path,
    timeout: int,
) -> dict[str, Any]:
    """Invoke behavioral_crosscheck across all branch pairs when at least two branches are evaluated."""
    t0 = time.monotonic()
    resolve_jev_cfg = _facade_attr("resolve_jev_live_config", resolve_jev_live_config)
    eval_gate = _facade_attr("evaluate_crosscheck_gate", evaluate_crosscheck_gate)
    append_ledger = _facade_attr("_append_routing_ledger_receipt", _append_routing_ledger_receipt)
    utc_now_iso = _facade_attr("_utc_now_iso", _utc_now_iso)
    sanitize_reason = _facade_attr("_sanitize_ranking_fallback_reason", _sanitize_ranking_fallback_reason)
    load_sibling = _facade_attr("_load_sibling_module", _load_sibling_module)
    resolve_scripts = _facade_attr("_resolve_scripts_dir", _resolve_scripts_dir)

    jev_cfg = resolve_jev_cfg()

    def _emit_ledger(out: dict[str, Any]) -> None:
        latency_ms = int((time.monotonic() - t0) * 1000)
        cc_passed, _ = eval_gate(out, policy=crosscheck_policy)
        append_ledger(
            repo_root,
            {
                "ts_utc": utc_now_iso(),
                "subsystem": "merge_train_crosscheck",
                "policy": crosscheck_policy,
                "verdict": out.get("verdict"),
                "passed": cc_passed,
                "branch_count": len(branches),
                "pairs_checked": int(out.get("pairs_checked", 0)),
                "jev_live": bool(out.get("jev_live", False)),
                "ranking_mode": str(out.get("ranking_mode", "deterministic_fallback")),
                "ranking_fallback_reason": sanitize_reason(
                    out.get("ranking_fallback_reason")
                ),
                "latency_ms": latency_ms,
            },
        )

    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        out: dict[str, Any] = {
            "enabled": True,
            "verdict": "inconclusive_env_error",
            "inconclusive_reason": "invalid crosscheck timeout",
            "policy": crosscheck_policy,
            "passed": False,
            "pairs_checked": 0,
            "checked_pairs": [],
            "pair_verdicts": [],
            "jev_live": False,
            "ranking_mode": "deterministic_fallback",
            "ranking_fallback_reason": "ranking_fallback",
        }
        _emit_ledger(out)
        return out

    if len(branches) < 2:
        out = {
            "enabled": True,
            "verdict": "no_interaction_in_probes",
            "policy": crosscheck_policy,
            "probes_coverage": {"total": 0, "executed": 0, "skipped": 0},
            "note": "single_branch_or_empty",
            "pairs_checked": 0,
            "checked_pairs": [],
            "pair_verdicts": [],
            "jev_live": False,
            "ranking_mode": "deterministic_fallback",
            "ranking_fallback_reason": "single_branch_or_empty",
        }
        _emit_ledger(out)
        return out

    probe_cmd = (crosscheck_cmd if crosscheck_cmd is not None else test_cmd) or ""
    if not probe_cmd.strip():
        out = {
            "enabled": True,
            "verdict": "no_probes",
            "inconclusive_reason": "empty crosscheck probe command",
            "policy": crosscheck_policy,
            "pairs_checked": 0,
            "checked_pairs": [],
            "pair_verdicts": [],
            "jev_live": False,
            "ranking_mode": "deterministic_fallback",
            "ranking_fallback_reason": "no_probes",
        }
        _emit_ledger(out)
        return out

    try:
        _bc = load_sibling("behavioral_crosscheck", base_dir=resolve_scripts())
        ProbeSpec = _bc.ProbeSpec
        run_crosscheck = _bc.run_crosscheck
    except (ImportError, AttributeError):
        out = {
            "enabled": True,
            "verdict": "inconclusive_env_error",
            "inconclusive_reason": "behavioral_crosscheck module unavailable",
            "policy": crosscheck_policy,
            "passed": False,
            "pairs_checked": 0,
            "checked_pairs": [],
            "pair_verdicts": [],
            "jev_live": False,
            "ranking_mode": "deterministic_fallback",
            "ranking_fallback_reason": "module_unavailable",
        }
        _emit_ledger(out)
        return out

    probes = [
        ProbeSpec(
            probe_id="train_contract",
            contract="merge_train_probe",
            cmd=probe_cmd,
            timeout_s=timeout,
        )
    ]

    def _pair_severity_rank(pair_raw: dict[str, Any], pair_passed: bool) -> int:
        verdict = pair_raw.get("verdict")
        if (
            pair_raw.get("p0_conflict") is True
            or pair_raw.get("interaction_detected") is True
            or verdict in {"interaction_found", "interaction_detected", "conflict", "p0_conflict"}
        ):
            return 0
        if (
            not pair_passed
            or (isinstance(verdict, str) and verdict.startswith("inconclusive_"))
            or verdict in {"error", "timeout", "failed"}
        ):
            return 1
        if verdict in {"inconclusive", "branch_already_broken", "skipped", "no_probes"}:
            return 2
        if verdict == "no_interaction_in_probes":
            return 3
        return 2

    sorted_branches = sorted(branches)
    pairs = list(itertools.combinations(sorted_branches, 2))
    pair_verdicts: list[dict[str, Any]] = []
    best_rank: int | None = None
    best_raw: dict[str, Any] = {}

    for branch_a, branch_b in pairs:
        call_kwargs: dict[str, Any] = {
            "base": base,
            "branch_a": branch_a,
            "branch_b": branch_b,
            "probes": probes,
            "repo_root": repo_root,
            "worktree_root": worktree_root,
            "timeout_s": timeout,
        }
        pair_fallback_reason: str | None = None
        try:
            if jev_cfg["configured"]:
                try:
                    pair_res = run_crosscheck(**call_kwargs, jev_rank=True)
                except TypeError:
                    pair_fallback_reason = "jev_type_error"
                    pair_res = run_crosscheck(**call_kwargs)
                except TimeoutError:
                    pair_fallback_reason = "jev_transport_timeout"
                    pair_res = run_crosscheck(**call_kwargs)
                except (OSError, RuntimeError, ValueError):
                    pair_fallback_reason = "jev_transport_error"
                    pair_res = run_crosscheck(**call_kwargs)
            else:
                pair_fallback_reason = "jev_unconfigured_offline"
                pair_res = run_crosscheck(**call_kwargs)
        except Exception as exc:
            safe_err = (
                "jev_transport_timeout"
                if isinstance(exc, TimeoutError)
                else "jev_transport_error"
            )
            pair_verdicts.append(
                {
                    "branch_a": branch_a,
                    "branch_b": branch_b,
                    "verdict": "inconclusive_env_error",
                    "passed": False,
                    "jev_live": False,
                    "ranking_mode": "error",
                    "ranking_fallback_reason": safe_err,
                }
            )
            out = {
                "enabled": True,
                "verdict": "inconclusive_env_error",
                "inconclusive_reason": f"crosscheck invocation failed: {type(exc).__name__}",
                "policy": crosscheck_policy,
                "passed": False,
                "jev_live": False,
                "ranking_mode": "error",
                "ranking_fallback_reason": safe_err,
                "pairs_checked": len(pair_verdicts),
                "checked_pairs": [list(p) for p in pairs[: len(pair_verdicts)]],
                "pair_verdicts": pair_verdicts,
            }
            _emit_ledger(out)
            return out

        if not isinstance(pair_res, dict) or _has_non_finite(pair_res):
            reason_msg = (
                "malformed crosscheck result"
                if not isinstance(pair_res, dict)
                else "non-finite value in crosscheck result"
            )
            pair_verdicts.append(
                {
                    "branch_a": branch_a,
                    "branch_b": branch_b,
                    "verdict": "inconclusive_env_error",
                    "passed": False,
                    "jev_live": False,
                    "ranking_mode": "error",
                    "ranking_fallback_reason": "ranking_fallback",
                }
            )
            out = {
                "enabled": True,
                "verdict": "inconclusive_env_error",
                "inconclusive_reason": reason_msg,
                "policy": crosscheck_policy,
                "passed": False,
                "jev_live": False,
                "ranking_mode": "error",
                "ranking_fallback_reason": "ranking_fallback",
                "pairs_checked": len(pair_verdicts),
                "checked_pairs": [list(p) for p in pairs[: len(pair_verdicts)]],
                "pair_verdicts": pair_verdicts,
            }
            _emit_ledger(out)
            return out

        pair_raw = pair_res
        if not jev_cfg["configured"]:
            pair_jev_live, pair_ranking_mode, pair_reason = (
                False,
                "deterministic_fallback",
                "jev_unconfigured_offline",
            )
        elif pair_fallback_reason is not None:
            pair_jev_live, pair_ranking_mode, pair_reason = (
                False,
                "deterministic_fallback",
                pair_fallback_reason,
            )
        elif pair_raw.get("ranking_source") == "jev_live":
            pair_jev_live, pair_ranking_mode, pair_reason = True, "jev_live", None
        else:
            raw_reason = pair_raw.get("ranking_fallback_reason")
            safe_reason = (
                "jev_transport_unavailable"
                if raw_reason is None or (isinstance(raw_reason, str) and not raw_reason.strip())
                else sanitize_reason(raw_reason, default="ranking_fallback")
            )
            pair_jev_live, pair_ranking_mode, pair_reason = (
                False,
                "deterministic_fallback",
                safe_reason,
            )

        pair_passed, _ = eval_gate(pair_raw, policy=crosscheck_policy)
        pair_verdicts.append(
            {
                "branch_a": branch_a,
                "branch_b": branch_b,
                "verdict": pair_raw.get("verdict"),
                "passed": pair_passed,
                "jev_live": pair_jev_live,
                "ranking_mode": pair_ranking_mode,
                "ranking_fallback_reason": pair_reason,
            }
        )
        rank = _pair_severity_rank(pair_raw, pair_passed)
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best_raw = pair_raw

    safe_keys = (
        "verdict",
        "probes_coverage",
        "p0_conflict",
        "interaction_detected",
        "inconclusive_reason",
        "note",
        "ranking_source",
    )
    out = {k: best_raw[k] for k in safe_keys if k in best_raw}
    all_live = all(pv["jev_live"] for pv in pair_verdicts)
    if all_live:
        agg_jev_live = True
        agg_ranking_mode = "jev_live"
        agg_reason: str | None = None
    else:
        agg_jev_live = False
        agg_ranking_mode = "deterministic_fallback"
        first_reason = next(
            (
                pv["ranking_fallback_reason"]
                for pv in pair_verdicts
                if pv["ranking_fallback_reason"] is not None
            ),
            None,
        )
        agg_reason = sanitize_reason(
            first_reason, default="jev_transport_unavailable"
        )
        if agg_reason is None:
            agg_reason = "jev_transport_unavailable"

    out["enabled"] = True
    out["policy"] = crosscheck_policy
    out["checked_pairs"] = [list(p) for p in pairs]
    out["pairs_checked"] = len(pairs)
    out["pair_verdicts"] = pair_verdicts
    out["jev_live"] = agg_jev_live
    out["ranking_mode"] = agg_ranking_mode
    out["ranking_fallback_reason"] = sanitize_reason(agg_reason)
    _emit_ledger(out)
    return out
