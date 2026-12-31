"""6-KPI Anti-Theater Wave RSI Scorecard.

Computes verifiable wave-level engineering health metrics strictly from
primary-source receipts, refusing synthetic, dry-run, unverified, or
pass-2-rewritten theater:

  1. ``pass1_astra_pass_rate``: audited PRs where ``pass_index == 1`` AND
     ``verdict == "PASS"`` AND ``sha == initial_pr_sha`` (excluding dry_run,
     skipped, and Pass-2+ retries).
  2. ``median_pr_open_to_merge_min`` + ``first_commit_to_merge_min``: median
     minutes from PR open and first commit to merge across non-draft merged PRs.
  3. ``organ_effective_ratio`` + ``live_effective_organs_count``: live organs
     with verified positive signal (measured savings, caught violations, or
     security blocks), excluding ``state == "discovered"``, ``dry_run``,
     ``fixture``, ``synthetic_test``, ``files_checked == 0``, and zero-benefit
     rows; also tracks ``autophagy_due`` across consecutive waves.
  4. ``host_self_upgrade_lag_min``: median minutes from merge commit to live
     host swap, strictly requiring ``canary_5of5_ok is True``.
  5. ``autonomous_reap_false_positive_count``: reaps where the target was
     ``RUNNING``, ``rescue_rc not in (0, None)``, or subsequent activity /
     DONE.json production occurred.
  6. ``zero_dollar_smartscript_share``: ``non_noop_zero_dollar_ops /
     total_mechanical_ops`` counting only ``execution_mode in {"system1",
     "native_blood"}`` with ``success is True``, ``non_noop is not False``,
     and ``dry_run is not True``.

Pure Python 3.10+ stdlib (with optional ``fractalpus.effective_work`` reuse).
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

try:
    from fractalpus.effective_work import (
        is_live_event as _ew_is_live_event,
        observed_savings as _ew_observed_savings,
    )
except Exception:  # noqa: BLE001
    _ew_is_live_event = None
    _ew_observed_savings = None


try:
    from fractalpus.consolidation.autophagy import extract_wave_id as _extract_wave_id
except Exception:  # noqa: BLE001
    _extract_wave_id = None


def _row_wave_id(row: Mapping[str, Any]) -> str:
    if _extract_wave_id is not None:
        return str(_extract_wave_id(dict(row)) or "").strip()
    detail = row.get("detail") if isinstance(row.get("detail"), Mapping) else {}
    return str(row.get("wave_id") or detail.get("wave_id") or "").strip()


_NON_INVOCATION_STATES: frozenset[str] = frozenset(
    {"discovered", "available", "enabled", "registered", "disabled", "skipped"}
)


SCHEMA_VERSION = "1.0"
DEFAULT_BANNER_MAX_CHARS = 320
_ZERO_DOLLAR_MODES: frozenset[str] = frozenset({"system1", "native_blood"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(obj, dict):
                rows.append(obj)
    except OSError:
        return []
    return rows


def _read_json_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, sort_keys=False, ensure_ascii=False) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(payload)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _append_jsonl_atomic(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)


def _is_live_event(row: Mapping[str, Any]) -> bool:
    if _ew_is_live_event is not None:
        return bool(_ew_is_live_event(row))
    provenance = row.get("provenance")
    source = provenance.get("source") if isinstance(provenance, Mapping) else provenance
    if source != "live_execution":
        return False
    return not any(
        data.get(flag)
        for data in (row, provenance, row.get("detail"))
        if isinstance(data, Mapping)
        for flag in ("dry_run", "fixture", "synthetic_test")
    )


def _observed_savings(row: Mapping[str, Any]) -> dict[str, float]:
    if _ew_observed_savings is not None:
        return dict(_ew_observed_savings(row))
    sources = [
        data
        for data in (row.get("detail"), row.get("provenance"), row)
        if isinstance(data, Mapping)
    ]
    if any(
        data.get("estimated")
        or data.get("is_estimate")
        or data.get("effective") == 0
        or data.get("effective_count") == 0
        for data in sources
    ):
        return {}
    measured = [data["measured_benefit"] for data in sources if "measured_benefit" in data]
    if measured:
        sources = [data for data in measured if isinstance(data, Mapping)]
    elif any(data.get("dogfood") for data in sources):
        return {}
    savings_keys = {
        "saved_ms": ("saved_ms",),
        "tokens_saved": ("tokens_saved", "saved_tokens"),
        "usd_saved": ("usd_saved", "cost_saved_usd", "saved_usd"),
    }
    out: dict[str, float] = {}
    for data in sources:
        if data.get("estimated") or data.get("is_estimate"):
            continue
        for key, aliases in savings_keys.items():
            val = next((data[a] for a in aliases if a in data), None)
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                continue
            num = float(val)
            if key == "tokens_saved" and not num.is_integer():
                continue
            if num > 0 and math.isfinite(num):
                out.setdefault(key, num)
    return out


def _as_int(value: Any, default: int | None = None) -> int | None:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float | None = None) -> float | None:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _load_astra_receipts(ops_dir: Path) -> list[dict[str, Any]]:
    receipts: list[dict[str, Any]] = []
    pre_pr_dir = ops_dir / "pre_pr_receipts"
    if pre_pr_dir.is_dir():
        for path in sorted(pre_pr_dir.glob("*.json")):
            data = _read_json_file(path)
            if data is not None:
                data.setdefault("_source_file", str(path))
                receipts.append(data)
    astra_dir = ops_dir / "astra_runs"
    if astra_dir.is_dir():
        for path in sorted(astra_dir.rglob("*.json")):
            data = _read_json_file(path)
            if data is not None:
                data.setdefault("_source_file", str(path))
                receipts.append(data)
    return receipts


def _is_non_synthetic_record(
    rec: Mapping[str, Any],
    *,
    wave_id: str | None = None,
) -> bool:
    """Shared anti-theater filter: reject dry_run/fixture/synthetic_test and foreign-wave rows."""
    for container in (rec, rec.get("provenance"), rec.get("detail")):
        if not isinstance(container, Mapping):
            continue
        for flag in ("dry_run", "fixture", "synthetic_test"):
            if container.get(flag) is True:
                return False
    prov = rec.get("provenance")
    if isinstance(prov, Mapping):
        src = str(prov.get("source") or "").strip().lower()
        if src and src not in ("live_execution", "live", "organic"):
            return False
    elif isinstance(prov, str) and prov.strip():
        if prov.strip().lower() not in ("live_execution", "live", "organic"):
            return False
    if wave_id:
        rec_wave = str(rec.get("wave_id") or "").strip()
        if rec_wave and rec_wave != wave_id:
            return False
    return True


def _compute_pass1_astra_kpi(
    receipts: Sequence[Mapping[str, Any]],
    *,
    wave_id: str | None = None,
) -> dict[str, Any]:
    """Compute Pass-1 Astra pass rate strictly excluding Pass-2+ retries, dry runs, and missing SHAs."""
    # Group by PR identity so Pass-2+ retries can NEVER overwrite a Pass-1 FAIL.
    pr_pass1_verdicts: dict[str, bool] = {}

    for idx, rec in enumerate(receipts):
        if not isinstance(rec, Mapping):
            continue
        if not _is_non_synthetic_record(rec, wave_id=wave_id):
            continue
        if rec.get("skipped") is True:
            continue
        verdict = str(rec.get("verdict") or rec.get("status") or "").strip().upper()
        if verdict in ("", "SKIPPED", "DRY_RUN"):
            continue
        pass_index = _as_int(rec.get("pass_index"), default=None)
        if pass_index is None:
            pass_index = _as_int(rec.get("pass"), default=None)
        if pass_index != 1:
            # Strictly exclude Pass-2+ retries or unindexed receipts.
            continue

        pr_key = str(
            rec.get("pr_number")
            or rec.get("pr_url")
            or rec.get("pr_id")
            or rec.get("branch")
            or rec.get("initial_pr_sha")
            or rec.get("_source_file")
            or f"receipt_{idx}"
        ).strip()

        sha = str(rec.get("sha") or rec.get("head_sha") or "").strip()
        initial_sha = str(rec.get("initial_pr_sha") or "").strip()
        # Require non-empty matching SHA evidence for Pass-1 PASS.
        sha_matches = bool(sha) and bool(initial_sha) and sha == initial_sha

        is_pass = verdict == "PASS" and sha_matches
        if pr_key in pr_pass1_verdicts:
            # Fail-closed: if any Pass-1 receipt for the same PR failed, keep FAIL.
            pr_pass1_verdicts[pr_key] = pr_pass1_verdicts[pr_key] and is_pass
        else:
            pr_pass1_verdicts[pr_key] = is_pass

    total = len(pr_pass1_verdicts)
    passed = sum(1 for v in pr_pass1_verdicts.values() if v)
    rate = round(passed / total, 4) if total > 0 else None
    return {
        "pass1_astra_pass_rate": rate,
        "pass1_astra_passed": passed,
        "pass1_astra_total": total,
    }


_PR_NUMBER_RE = re.compile(r"\(#(\d+)\)\s*$")
_REJECTED_EFFECT_STATES: frozenset[str] = frozenset(
    {"self_certified_rejected", "downgraded", "rejected", "failed", "theater"}
)


def _git_merged_pr_count(repo_root: str | Path | None, *, limit: int = 200) -> int:
    if repo_root is None:
        return 0
    root = Path(repo_root)
    if not (root / ".git").exists():
        return 0
    try:
        proc = subprocess.run(
            ["git", "log", f"-n{int(limit)}", "--format=%s"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    if proc.returncode != 0:
        return 0
    pr_numbers: set[str] = set()
    for line in proc.stdout.splitlines():
        m = _PR_NUMBER_RE.search(line.strip())
        if m:
            pr_numbers.add(m.group(1))
    return len(pr_numbers)


def _git_commit_utc(
    repo_root: str | Path | None,
    commit_sha: str,
    cache: dict[str, datetime | None] | None = None,
) -> datetime | None:
    sha = str(commit_sha or "").strip()
    if not sha or repo_root is None:
        return None
    if cache is not None and sha in cache:
        return cache[sha]
    root = Path(repo_root)
    dt: datetime | None = None
    if (root / ".git").exists():
        try:
            proc = subprocess.run(
                ["git", "show", "-s", "--format=%cI", sha],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0:
                dt = _parse_iso_utc(proc.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            dt = None
    if cache is not None:
        cache[sha] = dt
    return dt


def _is_canonical_effective(row: Mapping[str, Any], detail: Mapping[str, Any]) -> bool:
    """Return True if a live ledger row represents a verified canonical DecisionEffectV1 effect."""
    # Strict anti-theater & explicit unverified rejections FIRST (before any fallback evidence)
    for container in (row, detail):
        if container.get("effective") is False or container.get("effective") == 0:
            return False
        if container.get("unverified_effective") is True or container.get("verified") is False:
            return False
        for flag in ("dry_run", "fixture", "synthetic_test"):
            if container.get(flag) is True:
                return False
        eff_state = str(container.get("effectiveness_state") or "").strip().lower()
        de_state = str(container.get("decision_effect_state") or "").strip().lower()
        if eff_state in _REJECTED_EFFECT_STATES or de_state in _REJECTED_EFFECT_STATES:
            return False
        if eff_state in {"unverified", "not_verified", "invoked"}:
            return False
        if de_state in {"invoked", "unverified", "not_verified"}:
            return False

    state = str(row.get("state") or "").strip().lower()
    de_state = str(
        detail.get("decision_effect_state") or row.get("decision_effect_state") or ""
    ).strip().upper()
    eff_state = str(
        row.get("effectiveness_state") or detail.get("effectiveness_state") or ""
    ).strip().lower()

    if state == "effective" or de_state == "EFFECTIVE" or eff_state == "outcome_verified":
        # Check DecisionEffectV1 behavioral_delta / operational_credit / receipt_id if present
        decision_effect = detail.get("decision_effect")
        if isinstance(decision_effect, Mapping):
            delta = decision_effect.get("behavioral_delta")
            if isinstance(delta, Mapping):
                if delta.get("changed") is True:
                    return True
                if "before" in delta and "after" in delta and delta.get("before") != delta.get("after"):
                    return True
        op_credit = _as_float(detail.get("operational_credit"), default=None)
        if op_credit is not None:
            return op_credit > 0
        evidence = detail.get("evidence")
        if isinstance(evidence, Mapping) and str(evidence.get("receipt_id") or "").strip():
            return True
        return False
    return False


def _compute_pr_merge_kpi(
    merged_prs: Sequence[Mapping[str, Any]],
    *,
    wave_id: str | None = None,
    repo_root: str | Path | None = None,
    fallback_to_git: bool = False,
) -> dict[str, Any]:
    """Compute median PR open->merge and first_commit->merge minutes across non-draft PRs."""
    open_to_merge: list[float] = []
    commit_to_merge: list[float] = []
    counted = 0

    for pr in merged_prs:
        if not isinstance(pr, Mapping):
            continue
        if not _is_non_synthetic_record(pr, wave_id=wave_id):
            continue
        if pr.get("isDraft") is True or pr.get("is_draft") is True or pr.get("draft") is True:
            continue
        merged_dt = _parse_iso_utc(pr.get("mergedAt") or pr.get("merged_at"))
        created_dt = _parse_iso_utc(pr.get("createdAt") or pr.get("created_at"))
        if merged_dt is None or created_dt is None:
            continue
        open_min = (merged_dt - created_dt).total_seconds() / 60.0
        if open_min < 0.0:
            continue
        counted += 1
        open_to_merge.append(open_min)

        first_commit_dt = _parse_iso_utc(
            pr.get("firstCommitAt") or pr.get("first_commit_at")
        )
        if first_commit_dt is not None:
            commit_min = (merged_dt - first_commit_dt).total_seconds() / 60.0
            if commit_min >= 0.0:
                commit_to_merge.append(commit_min)

    historical_git_pr_estimate = 0
    if counted == 0 and fallback_to_git and (wave_id is None or wave_id == "wave-current"):
        historical_git_pr_estimate = _git_merged_pr_count(repo_root)

    return {
        "median_pr_open_to_merge_min": round(statistics.median(open_to_merge), 2)
        if open_to_merge
        else None,
        "first_commit_to_merge_min": round(statistics.median(commit_to_merge), 2)
        if commit_to_merge
        else None,
        "historical_git_pr_estimate": historical_git_pr_estimate,
        "merged_pr_count": counted,
    }


def _compute_organ_effectiveness_kpi(
    ledger_events: Sequence[Mapping[str, Any]],
    *,
    wave_id: str | None = None,
    prev_scorecard: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute live organ effectiveness strictly excluding theater/zero-benefit rows."""
    organ_invoked: dict[str, int] = {}
    organ_effective: dict[str, int] = {}
    known_organs: set[str] = set()
    live_invoked_events = 0
    live_effective_events = 0
    seen_invoked_exec_ids: set[str] = set()
    seen_effective_exec_ids: set[str] = set()

    for row in ledger_events:
        if not isinstance(row, Mapping):
            continue
        if wave_id:
            row_wave = _row_wave_id(row)
            if row_wave and row_wave != wave_id:
                continue
        organ = str(
            row.get("organ")
            or row.get("organ_id")
            or row.get("capability")
            or row.get("capability_id")
            or ""
        ).strip()
        if not organ:
            continue
        if organ in {"fractalpus.rsi.wave_scorecard", "rsi.wave_scorecard"}:
            continue
        state = str(row.get("state") or "").strip().lower()
        if state in _NON_INVOCATION_STATES:
            known_organs.add(organ)
            continue
        if not _is_live_event(row):
            continue

        detail = row.get("detail") if isinstance(row.get("detail"), Mapping) else {}
        files_checked = _as_int(
            detail.get("files_checked") if "files_checked" in detail else row.get("files_checked"),
            default=None,
        )
        violations_caught = _as_int(
            detail.get("violations_caught")
            if "violations_caught" in detail
            else row.get("violations_caught"),
            default=0,
        ) or 0
        blocked = bool(detail.get("blocked") or row.get("blocked"))

        # Exclude files_checked == 0 probes unless they actually caught a violation or blocked.
        if files_checked == 0 and violations_caught <= 0 and not blocked:
            known_organs.add(organ)
            continue

        known_organs.add(organ)
        exec_id = str(row.get("execution_id") or "").strip()
        exec_key = (organ, exec_id) if exec_id else None

        savings = _observed_savings(row)
        has_legacy_benefit = bool(savings) or violations_caught > 0 or blocked
        has_canonical_effect = _is_canonical_effective(row, detail)
        explicitly_unverified = (
            row.get("unverified_effective") is True
            or detail.get("unverified_effective") is True
            or str(detail.get("decision_effect_state") or row.get("decision_effect_state") or "").strip().upper()
            in {"INVOKED", "UNVERIFIED"}
        )
        has_verified_benefit = (not explicitly_unverified) and (has_legacy_benefit or has_canonical_effect)

        if state == "effective":
            # Avoid double-counting an effective row as a second invocation when (organ, execution_id) was invoked.
            if exec_key is None or exec_key not in seen_invoked_exec_ids:
                organ_invoked[organ] = organ_invoked.get(organ, 0) + 1
                live_invoked_events += 1
                if exec_key is not None:
                    seen_invoked_exec_ids.add(exec_key)
        else:
            if exec_key is None or exec_key not in seen_invoked_exec_ids:
                organ_invoked[organ] = organ_invoked.get(organ, 0) + 1
                live_invoked_events += 1
                if exec_key is not None:
                    seen_invoked_exec_ids.add(exec_key)

        if has_verified_benefit:
            if exec_key is None or exec_key not in seen_effective_exec_ids:
                organ_effective[organ] = organ_effective.get(organ, 0) + 1
                live_effective_events += 1
                if exec_key is not None:
                    seen_effective_exec_ids.add(exec_key)

    live_invoked_organs = len(organ_invoked)
    live_effective_organs = min(len(organ_effective), live_invoked_organs)
    ratio = (
        round(min(1.0, live_effective_organs / live_invoked_organs), 4)
        if live_invoked_organs > 0
        else None
    )

    per_organ_summary = {
        organ: {
            "invoked": organ_invoked.get(organ, 0),
            "effective_with_benefit": organ_effective.get(organ, 0),
        }
        for organ in sorted(known_organs)
    }

    # Autophagy due (Rev 62 Pillar 4): ONLY organs with invoked > 0 and
    # effective_with_benefit == 0 across 2 distinct consecutive waves may be
    # marked autophagy_due. Zero-invocation organs (invoked == 0) are
    # UNREALIZED_POTENTIAL, NEVER autophagy_due.
    autophagy_due: list[str] = []
    unrealized_potential: list[str] = [
        organ
        for organ in sorted(known_organs)
        if per_organ_summary[organ]["invoked"] == 0
    ]
    prev_wave_id = (
        str(prev_scorecard.get("wave_id") or "").strip()
        if isinstance(prev_scorecard, Mapping)
        else ""
    )
    is_distinct_prev = not (wave_id and prev_wave_id and prev_wave_id == wave_id)
    prev_organs = (
        prev_scorecard.get("organ_breakdown")
        if is_distinct_prev
        and isinstance(prev_scorecard, Mapping)
        and isinstance(prev_scorecard.get("organ_breakdown"), Mapping)
        else {}
    )
    if prev_organs:
        all_tracked = sorted(known_organs | set(str(k) for k in prev_organs.keys()))
        for organ in all_tracked:
            cur_info = per_organ_summary.get(organ, {"invoked": 0, "effective_with_benefit": 0})
            prev_info = prev_organs.get(organ)
            if not isinstance(prev_info, Mapping):
                continue
            cur_inv = _as_int(cur_info.get("invoked"), 0) or 0
            prev_inv = _as_int(prev_info.get("invoked"), 0) or 0
            if cur_inv == 0 or prev_inv == 0:
                continue
            cur_eff = _as_int(cur_info.get("effective_with_benefit"), 0) or 0
            prev_eff = _as_int(prev_info.get("effective_with_benefit"), 0) or 0
            if cur_eff == 0 and prev_eff == 0:
                autophagy_due.append(organ)

    return {
        "organ_effective_ratio": ratio,
        "live_effective_organs_count": live_effective_organs,
        "live_invoked_organs_count": live_invoked_organs,
        "live_effective_events": live_effective_events,
        "live_invoked_events": live_invoked_events,
        "organ_breakdown": per_organ_summary,
        "autophagy_due": autophagy_due,
        "unrealized_potential": unrealized_potential,
    }


def _compute_host_upgrade_lag_kpi(
    receipts: Sequence[Mapping[str, Any]],
    *,
    wave_id: str | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Compute median host self-upgrade lag (minutes), strictly requiring live canary_5of5_ok=True."""
    lags: list[float] = []
    commit_dt_cache: dict[str, datetime | None] = {}
    for rec in receipts:
        if not isinstance(rec, Mapping):
            continue
        if not _is_non_synthetic_record(rec, wave_id=wave_id):
            continue
        if rec.get("canary_5of5_ok") is not True:
            continue
        if rec.get("rolled_back") is True:
            continue
        if rec.get("ok") is False:
            continue
        lag = _as_float(rec.get("lag_min"), default=None)
        if lag is None:
            swap_dt = _parse_iso_utc(rec.get("live_swap_utc"))
            merge_dt = _parse_iso_utc(rec.get("merge_commit_utc"))
            if merge_dt is None and rec.get("merge_commit_sha"):
                merge_dt = _git_commit_utc(
                    repo_root,
                    str(rec.get("merge_commit_sha")),
                    cache=commit_dt_cache,
                )
            if swap_dt is not None and merge_dt is not None:
                lag = (swap_dt - merge_dt).total_seconds() / 60.0
        if lag is not None and lag >= 0.0:
            lags.append(lag)

    return {
        "host_self_upgrade_lag_min": round(statistics.median(lags), 2) if lags else None,
        "verified_host_upgrades_count": len(lags),
    }


def _compute_reap_false_positive_kpi(
    reap_events: Sequence[Mapping[str, Any]],
    *,
    wave_id: str | None = None,
) -> dict[str, Any]:
    """Count autonomous reap false positives from live reap_audit.jsonl."""
    total = 0
    false_positives = 0
    for rec in reap_events:
        if not isinstance(rec, Mapping):
            continue
        if not _is_non_synthetic_record(rec, wave_id=wave_id):
            continue
        total += 1
        live_state = str(rec.get("live_state_at_reap") or "").strip().upper()
        rescue_rc = rec.get("rescue_rc")
        bad_rescue = (
            rescue_rc is not None
            and not isinstance(rescue_rc, bool)
            and _as_int(rescue_rc, default=0) != 0
        )
        is_fp = (
            live_state == "RUNNING"
            or bad_rescue
            or rec.get("subsequent_activity") is True
            or rec.get("produced_done_after_reap") is True
            or rec.get("false_positive") is True
        )
        if is_fp:
            false_positives += 1

    return {
        "autonomous_reap_false_positive_count": false_positives,
        "autonomous_reap_total_count": total,
    }


def _compute_zero_dollar_smartscript_kpi(
    smartscript_receipts: Sequence[Mapping[str, Any]],
    mechanical_ops_receipts: Sequence[Mapping[str, Any]] = (),
    *,
    wave_id: str | None = None,
) -> dict[str, Any]:
    """Compute non-noop $0 SmartScript share over all live non-dry-run mechanical ops."""
    zero_dollar_ops = 0
    total_mechanical_ops = 0

    for rec in smartscript_receipts:
        if not isinstance(rec, Mapping):
            continue
        if not _is_non_synthetic_record(rec, wave_id=wave_id):
            continue
        total_mechanical_ops += 1
        mode = str(rec.get("execution_mode") or "").strip().lower()
        success = rec.get("success") is True
        non_noop = rec.get("non_noop") is not False
        if mode in _ZERO_DOLLAR_MODES and success and non_noop:
            zero_dollar_ops += 1

    for rec in mechanical_ops_receipts:
        if not isinstance(rec, Mapping):
            continue
        if not _is_non_synthetic_record(rec, wave_id=wave_id):
            continue
        total_mechanical_ops += 1
        mode = str(rec.get("execution_mode") or "").strip().lower()
        success = rec.get("success") is True
        non_noop = rec.get("non_noop") is not False
        if mode in _ZERO_DOLLAR_MODES and success and non_noop:
            zero_dollar_ops += 1

    share = (
        round(zero_dollar_ops / total_mechanical_ops, 4)
        if total_mechanical_ops > 0
        else None
    )
    return {
        "zero_dollar_smartscript_share": share,
        "zero_dollar_ops_count": zero_dollar_ops,
        "total_mechanical_ops_count": total_mechanical_ops,
    }


def _load_previous_scorecard(
    ops_dir: Path,
    *,
    current_wave_id: str | None = None,
) -> dict[str, Any] | None:
    history = _read_jsonl(ops_dir / "rsi" / "wave_scorecard.jsonl")
    for entry in reversed(history):
        if current_wave_id and str(entry.get("wave_id") or "").strip() == current_wave_id:
            continue
        return entry
    latest = _read_json_file(ops_dir / "rsi" / "latest_wave_scorecard.json")
    if latest is not None:
        if current_wave_id and str(latest.get("wave_id") or "").strip() == current_wave_id:
            return None
        return latest
    return None


def _emit_rsi_decision_effect(
    *,
    organ_id: str,
    surface: str,
    event: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    dry_run: bool = False,
    ops_dir: str | Path | None = None,
    detail: dict[str, Any] | None = None,
    latency_ms: float = 0.0,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed

        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    eff_ops: Path | str | None = (
        ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    )
    if not eff_ops:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_prov = "dry_run" if dry_run else "live_execution"
    eff = False if dry_run else bool(effective)
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "surface": surface,
        "event": event,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if eff else "INVOKED",
        "provenance": eff_prov,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(eff),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"rsi:{surface}:{event}",
            invoked=True,
            effective=bool(eff),
            latency_ms=float(latency_ms),
            provenance=eff_prov,
            decision_contract=contract,
            decision_effect=effect,
            detail=detail,
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _compute_foom_dimensions(
    ledger_events: Sequence[Mapping[str, Any]],
    ops_dir: Path,
    *,
    wave_id: str | None = None,
) -> dict[str, Any]:
    """Compute optional FOOM dimensions strictly from real receipts (never fabricated)."""
    latencies: list[float] = []
    for row in ledger_events:
        if (
            not isinstance(row, Mapping)
            or not _is_live_event(row)
            or not _is_non_synthetic_record(row, wave_id=wave_id)
        ):
            continue
        detail = row.get("detail") if isinstance(row.get("detail"), Mapping) else {}
        ms = _as_float(row.get("latency_ms"), default=None)
        if ms is None or ms <= 0.0:
            ms = _as_float(detail.get("ms"), default=None)
        if ms is not None and ms > 0.0:
            latencies.append(ms)
    hook_latency_ms_p50 = round(statistics.median(latencies), 3) if latencies else None

    prevented_disaster_credits: int | None = None
    gw_path = ops_dir / "eval" / "gravity_well_interventions.jsonl"
    if gw_path.is_file():
        try:
            from fractalpus.metacognition.intervention_bridge import InterventionBridge

            bridge = InterventionBridge(repo_root=ops_dir.parent, log_path=gw_path)
            stats = bridge.compute_stats()
            if isinstance(stats, Mapping) and "prevented_impulses" in stats:
                prevented_disaster_credits = _as_int(stats.get("prevented_impulses"), default=None)
        except Exception:  # noqa: BLE001
            rows = _read_jsonl(gw_path)
            if rows:
                prevented_disaster_credits = sum(
                    1
                    for r in rows
                    if r.get("prevented") is True
                    or r.get("outcome") == "prevented"
                    or (r.get("outcome") == "pivoted" and r.get("plan_delta_detected") is True)
                )

    perturbation_pass_rate: float | None = None
    pert_rows = [
        r
        for r in _read_jsonl(ops_dir / "eval" / "perturbation_receipts.jsonl")
        if _is_non_synthetic_record(r, wave_id=wave_id)
    ]
    if pert_rows:
        passed = sum(
            1
            for r in pert_rows
            if r.get("passed") is True or str(r.get("verdict") or "").upper() == "PASS"
        )
        perturbation_pass_rate = round(passed / len(pert_rows), 4)

    generational_e_value: float | None = None
    eval_rows = [
        r
        for r in _read_jsonl(ops_dir / "eval" / "e_value_receipts.jsonl")
        if _is_non_synthetic_record(r, wave_id=wave_id)
    ]
    if eval_rows:
        for r in reversed(eval_rows):
            ev = _as_float(r.get("e_value") or r.get("generational_e_value"), default=None)
            if ev is not None:
                generational_e_value = round(ev, 4)
                break

    return {
        "hook_latency_ms_p50": hook_latency_ms_p50,
        "prevented_disaster_credits": prevented_disaster_credits,
        "perturbation_pass_rate": perturbation_pass_rate,
        "generational_e_value": generational_e_value,
    }


def compute_wave_scorecard(
    repo_root: str | Path,
    *,
    wave_id: str = "wave-current",
    ops_dir: str | Path | None = None,
    astra_receipts: Sequence[Mapping[str, Any]] | None = None,
    merged_prs: Sequence[Mapping[str, Any]] | None = None,
    ledger_events: Sequence[Mapping[str, Any]] | None = None,
    host_upgrade_receipts: Sequence[Mapping[str, Any]] | None = None,
    reap_events: Sequence[Mapping[str, Any]] | None = None,
    smartscript_receipts: Sequence[Mapping[str, Any]] | None = None,
    mechanical_ops_receipts: Sequence[Mapping[str, Any]] | None = None,
    prev_scorecard: Mapping[str, Any] | None = None,
    emit_ledger: bool = False,
) -> dict[str, Any]:
    """Compute the 6-KPI anti-theater Wave RSI Scorecard from receipts."""
    root = Path(repo_root)
    resolved_ops = Path(ops_dir) if ops_dir is not None else (root / ".ops")

    eff_wave_id = str(wave_id or "wave-current").strip() or "wave-current"
    eff_prev = (
        dict(prev_scorecard)
        if isinstance(prev_scorecard, Mapping)
        else _load_previous_scorecard(resolved_ops, current_wave_id=eff_wave_id)
    )

    eff_astra = (
        list(astra_receipts)
        if astra_receipts is not None
        else _load_astra_receipts(resolved_ops)
    )
    eff_prs_from_file = merged_prs is None
    eff_prs = (
        list(merged_prs)
        if merged_prs is not None
        else _read_jsonl(resolved_ops / "rsi" / "merged_prs.jsonl")
    )
    eff_ledger = (
        list(ledger_events)
        if ledger_events is not None
        else _read_jsonl(resolved_ops / "capability_ledger.jsonl")
    )
    eff_upgrades = (
        list(host_upgrade_receipts)
        if host_upgrade_receipts is not None
        else _read_jsonl(resolved_ops / "rsi" / "host_upgrade_receipts.jsonl")
    )
    eff_reaps = (
        list(reap_events)
        if reap_events is not None
        else _read_jsonl(resolved_ops / "autopilot" / "reap_audit.jsonl")
    )
    eff_ss = (
        list(smartscript_receipts)
        if smartscript_receipts is not None
        else _read_jsonl(resolved_ops / "smartscripts" / "exec_receipts.jsonl")
    )
    eff_mech = (
        list(mechanical_ops_receipts)
        if mechanical_ops_receipts is not None
        else _read_jsonl(resolved_ops / "rsi" / "mechanical_ops.jsonl")
    )

    kpi1 = _compute_pass1_astra_kpi(eff_astra, wave_id=eff_wave_id)
    kpi2 = _compute_pr_merge_kpi(
        eff_prs,
        wave_id=eff_wave_id,
        repo_root=root,
        fallback_to_git=eff_prs_from_file,
    )
    kpi3 = _compute_organ_effectiveness_kpi(
        eff_ledger, wave_id=eff_wave_id, prev_scorecard=eff_prev
    )
    kpi4 = _compute_host_upgrade_lag_kpi(
        eff_upgrades, wave_id=eff_wave_id, repo_root=root
    )
    kpi5 = _compute_reap_false_positive_kpi(eff_reaps, wave_id=eff_wave_id)
    kpi6 = _compute_zero_dollar_smartscript_kpi(eff_ss, eff_mech, wave_id=eff_wave_id)
    foom_dims = _compute_foom_dimensions(eff_ledger, resolved_ops, wave_id=eff_wave_id)

    scorecard = {
        "schema_version": SCHEMA_VERSION,
        "wave_id": eff_wave_id,
        "computed_utc": _utc_now_iso(),
        **kpi1,
        **kpi2,
        **kpi3,
        **kpi4,
        **kpi5,
        **kpi6,
        **foom_dims,
    }
    _ = emit_ledger
    return scorecard


def record_wave_scorecard(
    repo_root: str | Path,
    *,
    wave_id: str = "wave-current",
    ops_dir: str | Path | None = None,
    emit_ledger: bool = True,
    **kwargs: Any,
) -> tuple[dict[str, Any], Path, Path]:
    """Compute and atomically persist the Wave RSI Scorecard to JSONL + latest JSON."""
    t0 = time.perf_counter()
    root = Path(repo_root)
    resolved_ops = Path(ops_dir) if ops_dir is not None else (root / ".ops")
    scorecard = compute_wave_scorecard(
        root,
        wave_id=wave_id,
        ops_dir=resolved_ops,
        emit_ledger=False,
        **kwargs,
    )
    history_path = resolved_ops / "rsi" / "wave_scorecard.jsonl"
    latest_path = resolved_ops / "rsi" / "latest_wave_scorecard.json"
    _append_jsonl_atomic(history_path, scorecard)
    _atomic_write_json(latest_path, scorecard)
    eff_wave_id = str(scorecard.get("wave_id") or wave_id or "wave-current").strip() or "wave-current"
    if emit_ledger:
        elapsed_ms = max(0.001, round((time.perf_counter() - t0) * 1000.0, 3))
        artifacts_written = int(history_path.is_file()) + int(latest_path.is_file())
        is_effective = artifacts_written == 2
        detail: dict[str, Any] = {
            "wave_id": eff_wave_id,
            "elapsed_ms": elapsed_ms,
            "artifacts_written": artifacts_written,
            "live_invoked_organs_count": scorecard["live_invoked_organs_count"],
            "live_effective_organs_count": scorecard["live_effective_organs_count"],
            "unrealized_potential_count": len(scorecard["unrealized_potential"]),
        }
        if is_effective:
            detail["measured_benefit"] = {
                "scorecards_recorded": 1,
                "artifacts_written": artifacts_written,
            }
        _emit_rsi_decision_effect(
            organ_id="fractalpus.rsi.wave_scorecard",
            surface="stop",
            event="rsi.wave_scorecard.recorded",
            consumer_id="fractalpus.consolidation.sleep_engine_consumer",
            activation_mechanism="fractalpus/rsi/wave_scorecard.py:record_wave_scorecard",
            before=f"wave={eff_wave_id}:unrecorded",
            after=f"recorded:wave={eff_wave_id}:artifacts={artifacts_written}",
            receipt_id=f"scorecard:{eff_wave_id}:{scorecard['computed_utc']}",
            effective=is_effective,
            ops_dir=resolved_ops,
            latency_ms=elapsed_ms,
            detail=detail,
        )
    return scorecard, history_path, latest_path


def _fmt_pct(val: Any) -> str:
    num = _as_float(val, default=None)
    if num is None:
        return "n/a"
    return f"{round(num * 100.0)}%"


def _fmt_min(val: Any) -> str:
    num = _as_float(val, default=None)
    if num is None:
        return "n/a"
    if num.is_integer():
        return f"{int(num)}m"
    return f"{num:.1f}m"


def format_scorecard_banner(
    scorecard: Mapping[str, Any],
    prev_scorecard: Mapping[str, Any] | None = None,
    max_chars: int = DEFAULT_BANNER_MAX_CHARS,
) -> str:
    """Format a compact single-line ``[RSI-SCORECARD ...]`` banner guaranteed <= max_chars."""
    if not isinstance(scorecard, Mapping) or max_chars <= 0:
        return ""
    _ = prev_scorecard
    wave_id = str(scorecard.get("wave_id") or "wave").strip() or "wave"
    pass1 = _fmt_pct(scorecard.get("pass1_astra_pass_rate"))
    merge_p50 = _fmt_min(scorecard.get("median_pr_open_to_merge_min"))
    organ_eff = _fmt_pct(scorecard.get("organ_effective_ratio"))
    live_n = _as_int(scorecard.get("live_effective_organs_count"), 0) or 0
    upgrade_lag = _fmt_min(scorecard.get("host_self_upgrade_lag_min"))
    false_reaps = _as_int(scorecard.get("autonomous_reap_false_positive_count"), 0) or 0
    zero_share = _fmt_pct(scorecard.get("zero_dollar_smartscript_share"))

    base = (
        f"[RSI-SCORECARD {wave_id}] "
        f"pass1_astra={pass1} | "
        f"pr_merge_p50={merge_p50} | "
        f"organ_eff={organ_eff}({live_n} live) | "
        f"upgrade_lag={upgrade_lag} | "
        f"false_reaps={false_reaps} | "
        f"$0_share={zero_share}"
    )

    autophagy = scorecard.get("autophagy_due")
    if isinstance(autophagy, Sequence) and not isinstance(autophagy, (str, bytes)):
        names = [str(x).strip() for x in autophagy if str(x).strip()]
        if names:
            suffix = f" | autophagy_due=[{','.join(names[:4])}]"
            if len(base) + len(suffix) <= max_chars:
                base += suffix

    if len(base) > max_chars:
        if max_chars <= 3:
            return base[:max_chars]
        return base[: max_chars - 3].rstrip() + "..."
    return base


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wave_scorecard",
        description="Compute and optionally persist the 6-KPI anti-theater Wave RSI Scorecard.",
    )
    parser.add_argument("--repo", default=".", help="Repository root path.")
    parser.add_argument("--wave-id", default="wave-current", help="Wave identifier.")
    parser.add_argument(
        "--write",
        action="store_true",
        help="Persist scorecard to .ops/rsi/wave_scorecard.jsonl and latest_wave_scorecard.json.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit full scorecard JSON to stdout.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.write:
        scorecard, _, _ = record_wave_scorecard(args.repo, wave_id=args.wave_id)
    else:
        scorecard = compute_wave_scorecard(args.repo, wave_id=args.wave_id)
    if args.json:
        sys.stdout.write(json.dumps(scorecard, indent=2, ensure_ascii=False) + "\n")
    else:
        sys.stdout.write(format_scorecard_banner(scorecard) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
