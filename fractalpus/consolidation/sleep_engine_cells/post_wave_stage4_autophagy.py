"""Post-wave Stage 4 evolution firewall and wave-tagged autophagy candidates."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
import re
import tempfile
import time

from fractalpus.effective_work import is_live_event
from fractalpus.effective_work import observed_savings

from ._common import (
    _facade,
    _iter_jsonl_safe,
    _read_json_safe,
)
from .post_wave_stage1 import _is_live_post_wave_input

def _convert_paired_observations(raw: Any) -> Any:
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        converted: dict[str, list[tuple[float, float]]] = {}
        for axis, pairs in raw.items():
            if not isinstance(pairs, Sequence):
                continue
            converted[str(axis)] = [
                (float(pair[0]), float(pair[1]))
                for pair in pairs
                if isinstance(pair, Sequence) and len(pair) >= 2
            ]
        return converted
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        out: list[tuple[dict[str, float], dict[str, float]]] = []
        for item in raw:
            if isinstance(item, Sequence) and len(item) >= 2:
                b, c = item[0], item[1]
                if isinstance(b, Mapping) and isinstance(c, Mapping):
                    out.append(
                        (
                            {str(k): float(v) for k, v in b.items()},
                            {str(k): float(v) for k, v in c.items()},
                        )
                    )
        return out
    return None


def _stage4_evolution_firewall(
    ops_path: Path,
    *,
    dry_run: bool,
    evalue_min_promote: float,
    candidates: Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any]:
    t0 = _facade("time", time).perf_counter()
    from fractalpus.arena_v2.eval_firewall import (
        EvalFirewall,
        EvalFirewallConfig,
        MutantCandidate,
    )
    from fractalpus.arena_v2.signed_leaderboard import ReleaseMetrics

    min_evalue = max(20.0, float(evalue_min_promote))
    discovered: list[dict[str, Any]] = []

    cand_dir = ops_path / "evolution" / "candidates"
    if cand_dir.is_dir():
        for cand_file in sorted(cand_dir.glob("*.json"), key=lambda p: p.name):
            parsed = _facade("_read_json_safe", _read_json_safe)(cand_file)
            if isinstance(parsed, dict) and _facade("_is_live_post_wave_input", _is_live_post_wave_input)(parsed):
                discovered.append(parsed)
    if candidates:
        for item in candidates:
            if isinstance(item, Mapping) and _facade("_is_live_post_wave_input", _is_live_post_wave_input)(item):
                discovered.append(dict(item))

    verdicts: list[dict[str, Any]] = []
    promoted_count = 0
    rejected_count = 0

    def _run_with_paths(neg_path: Path, lb_path: Path) -> None:
        nonlocal promoted_count, rejected_count
        for idx, cand in enumerate(discovered):
            require_holdout = bool(cand.get("prev_holdouts") and cand.get("new_holdouts"))
            cfg = EvalFirewallConfig(
                negative_ledger_path=neg_path,
                leaderboard_path=lb_path,
                evalue_min_promote=min_evalue,
                require_holdout_novelty=require_holdout,
            )
            firewall = EvalFirewall(cfg)
            raw_rm = cand.get("release_metrics")
            release_metrics = None
            if isinstance(raw_rm, Mapping):
                release_metrics = ReleaseMetrics(**dict(raw_rm))
            mutant = MutantCandidate(
                mutant_id=str(cand.get("mutant_id") or f"candidate-{idx}"),
                proposal_id=str(cand.get("proposal_id") or f"proposal-{idx}"),
                target_path=str(cand.get("target_path") or "fractalpus/unknown.py"),
                before_source=cand.get("before_source"),
                after_source=str(cand.get("after_source") or ""),
                diff_text=str(cand.get("diff_text") or ""),
                release_tag=str(cand.get("release_tag") or "post-wave"),
                commit_sha=str(cand.get("commit_sha") or ""),
                risk_tier=str(cand.get("risk_tier") or "core_bus_hooks_security"),
                metadata=dict(cand.get("metadata") or {}),
                paired_observations=_facade("_convert_paired_observations", _convert_paired_observations)(cand.get("paired_observations")),
                prev_holdouts=cand.get("prev_holdouts"),
                new_holdouts=cand.get("new_holdouts"),
                release_metrics=release_metrics,
                nonconformity_score=cand.get("nonconformity_score"),
                jev_status=str(cand.get("jev_status") or "ok"),
                run_pbt=bool(cand.get("run_pbt", False)),
                holdout_count=int(cand.get("holdout_count", 0)),
            )
            verdict = firewall.evaluate(mutant)
            vdict = verdict.to_dict()
            if verdict.verdict == "PROMOTE" and (
                verdict.e_value is None or float(verdict.e_value) < min_evalue
            ):
                entry_sha = firewall.negative_ledger.append_rejection(
                    {
                        "mutant_id": mutant.mutant_id,
                        "proposal_id": mutant.proposal_id,
                        "patch_sha256": verdict.patch_sha256,
                        "target_path": mutant.target_path,
                        "violation_type": "evalue-not-promoted",
                        "reason": (
                            f"Fail-closed e-value gate: e_value={verdict.e_value!r} "
                            f"< min_evalue={min_evalue}"
                        ),
                        "shrunk_counterexample": verdict.shrunk_counterexample,
                        "evidence": dict(verdict.evidence),
                        "e_value": verdict.e_value,
                        "e_value_trajectory": verdict.e_value_trajectory,
                    }
                )
                vdict["verdict"] = "REJECT"
                vdict["violation_type"] = "evalue-not-promoted"
                vdict["reason"] = (
                    f"Fail-closed e-value gate: e_value={verdict.e_value!r} "
                    f"< min_evalue={min_evalue}"
                )
                vdict["negative_ledger_entry_sha256"] = entry_sha
                vdict["leaderboard_entry_hash"] = None

            if vdict["verdict"] == "PROMOTE":
                promoted_count += 1
            else:
                rejected_count += 1
            verdicts.append(vdict)

    if dry_run:
        with tempfile.TemporaryDirectory(prefix="fp_eval_fw_dry_") as tmp_dir:
            neg_ledger_path = Path(tmp_dir) / "negative_ledger.jsonl"
            leaderboard_path = Path(tmp_dir) / "pareto_leaderboard.jsonl"
            _run_with_paths(neg_ledger_path, leaderboard_path)
    else:
        evo_dir = ops_path / "evolution"
        neg_ledger_path = evo_dir / "negative_ledger.jsonl"
        leaderboard_path = evo_dir / "pareto_leaderboard.jsonl"
        _run_with_paths(neg_ledger_path, leaderboard_path)

    elapsed_ms = max(0.001, round((_facade("time", time).perf_counter() - t0) * 1000.0, 3))
    return {
        "status": "ok",
        "elapsed_ms": elapsed_ms,
        "evalue_min_promote": min_evalue,
        "candidates_discovered": len(discovered),
        "evaluated_count": len(verdicts),
        "promoted_count": promoted_count,
        "rejected_count": rejected_count,
        "negative_ledger_path": str(neg_ledger_path),
        "leaderboard_path": str(leaderboard_path),
        "verdicts": verdicts,
    }


def _extract_real_wave_id(row: Mapping[str, Any]) -> str:
    """Return an explicit non-empty ``wave_id``; never fabricate from ``execution_id``."""
    for container in (row, row.get("detail"), row.get("provenance")):
        if not isinstance(container, Mapping):
            continue
        raw = container.get("wave_id")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


def _row_has_verified_positive_signal(row: Mapping[str, Any]) -> bool:
    """Require real positive signal (measured benefit, savings, or catches) for effective credit."""
    if _facade("observed_savings", observed_savings)(row):
        return True
    for container in (row, row.get("detail")):
        if not isinstance(container, Mapping):
            continue
        mb = container.get("measured_benefit")
        if isinstance(mb, (int, float)) and not isinstance(mb, bool) and mb > 0:
            return True
        if isinstance(mb, Mapping) and any(
            isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
            for v in mb.values()
        ):
            return True
        vc = container.get("violations_caught")
        if isinstance(vc, (int, float)) and not isinstance(vc, bool) and vc > 0:
            return True
        if container.get("blocked") is True:
            return True
    return False


def compute_wave_tagged_autophagy_candidates(
    ops_dir: Path | str,
    *,
    min_waves: int = 2,
) -> dict[str, Any]:
    """Compute 2-wave autophagy candidates STRICTLY from real ``wave_id``-tagged live rows.

    Enforces P0 quarantine: refuses to prune or flag any organ when fewer than
    ``min_waves`` distinct genuinely ``wave_id``-tagged waves exist, ignores
    untagged/fake-effective historical rows, quarantines malformed numeric rows,
    and orders waves chronologically across both history and ledger sources.
    """
    ops_path = Path(ops_dir)
    threshold = max(2, int(min_waves))
    seen_index: dict[str, int] = {}
    wave_first_ts: dict[str, float] = {}
    # organ_id -> {wave_id: [invoked, effective]}
    per_organ: dict[str, dict[str, list[int]]] = {}
    untagged_ignored = 0
    malformed_rows_quarantined = 0

    def _parse_row_ts(row: dict[str, Any]) -> float | None:
        for key in ("timestamp_utc", "ts_utc", "recorded_at", "evaluated_utc", "timestamp", "ts"):
            raw = row.get(key)
            if raw is None or isinstance(raw, bool):
                continue
            if isinstance(raw, (int, float)):
                return float(raw)
            if isinstance(raw, str):
                text = raw.strip()
                if not text:
                    continue
                try:
                    return float(text)
                except ValueError:
                    pass
                try:
                    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    return dt.timestamp()
                except ValueError:
                    continue
        return None

    def _safe_nonneg_int(val: Any) -> int | None:
        if val is None:
            return 0
        if isinstance(val, bool):
            return 0
        if isinstance(val, int):
            return max(0, val)
        if isinstance(val, float):
            return max(0, int(val))
        if isinstance(val, str):
            text = val.strip()
            if not text:
                return 0
            try:
                return max(0, int(text))
            except ValueError:
                return None
        return None

    def _natural_wave_key(wid: str) -> tuple[tuple[int, int | str], ...]:
        tokens: list[tuple[int, int | str]] = []
        for part in re.split(r"(\d+)", wid.lower()):
            if not part:
                continue
            if part.isdigit():
                tokens.append((0, int(part)))
            else:
                tokens.append((1, part))
        return tuple(tokens)

    def _record_wave_id(wid: str, row_ts: float | None) -> None:
        if wid not in seen_index:
            seen_index[wid] = len(seen_index)
        if row_ts is not None:
            prev = wave_first_ts.get(wid)
            if prev is None or row_ts < prev:
                wave_first_ts[wid] = row_ts

    history_path = ops_path / "consolidation" / "organ_effectiveness_history.jsonl"
    for row in _facade("_iter_jsonl_safe", _iter_jsonl_safe)(history_path):
        if not isinstance(row, dict) or not _facade("_is_live_post_wave_input", _is_live_post_wave_input)(row):
            continue
        wid = _facade("_extract_real_wave_id", _extract_real_wave_id)(row)
        if not wid:
            untagged_ignored += 1
            continue
        oid = str(row.get("organ_id") or row.get("capability_id") or row.get("id") or "").strip()
        if not oid:
            continue
        inv = _safe_nonneg_int(row.get("invoked"))
        raw_eff = _safe_nonneg_int(row.get("effective"))
        if inv is None or raw_eff is None:
            malformed_rows_quarantined += 1
            continue
        _record_wave_id(wid, _parse_row_ts(row))
        eff = raw_eff if (raw_eff > 0 and ("measured_benefit" not in row or _facade("_row_has_verified_positive_signal", _row_has_verified_positive_signal)(row))) else 0
        bucket = per_organ.setdefault(oid, {}).setdefault(wid, [0, 0])
        bucket[0] += inv
        bucket[1] += eff

    ledger_path = ops_path / "capability_ledger.jsonl"
    for row in _facade("_iter_jsonl_safe", _iter_jsonl_safe)(ledger_path):
        if not isinstance(row, dict):
            continue
        state = str(row.get("state") or row.get("stage") or "").strip().lower()
        if state == "discovered":
            continue
        prov = row.get("provenance")
        if prov is not None and not _facade("is_live_event", is_live_event)(row):
            continue
        if not _facade("_is_live_post_wave_input", _is_live_post_wave_input)(row):
            continue
        wid = _facade("_extract_real_wave_id", _extract_real_wave_id)(row)
        if not wid:
            untagged_ignored += 1
            continue
        oid = str(row.get("organ_id") or row.get("capability_id") or row.get("id") or "").strip().removeprefix("organ:").strip()
        if not oid:
            continue
        _record_wave_id(wid, _parse_row_ts(row))
        inv_delta = 1 if state == "invoked" else 0
        eff_delta = 1 if (state == "effective" and _facade("_row_has_verified_positive_signal", _row_has_verified_positive_signal)(row)) else 0
        bucket = per_organ.setdefault(oid, {}).setdefault(wid, [0, 0])
        bucket[0] += inv_delta
        bucket[1] += eff_delta

    all_waves = list(seen_index.keys())
    if all_waves and all(w in wave_first_ts for w in all_waves):
        wave_order = sorted(
            all_waves,
            key=lambda w: (wave_first_ts[w], _natural_wave_key(w), seen_index[w]),
        )
    elif all_waves and all(any(ch.isdigit() for ch in w) for w in all_waves):
        wave_order = sorted(
            all_waves,
            key=lambda w: (_natural_wave_key(w), wave_first_ts.get(w, float("inf")), seen_index[w]),
        )
    else:
        wave_order = sorted(
            all_waves,
            key=lambda w: (wave_first_ts.get(w, float("inf")), _natural_wave_key(w), seen_index[w]),
        )

    if len(wave_order) < threshold:
        return {
            "quarantined": True,
            "quarantine_reason": f"insufficient_wave_tagged_history:{len(wave_order)}<{threshold}",
            "min_waves_required": threshold,
            "tagged_waves_count": len(wave_order),
            "tagged_waves": wave_order,
            "untagged_rows_ignored": untagged_ignored,
            "malformed_rows_quarantined": malformed_rows_quarantined,
            "candidates": [],
            "compost_ids": [],
        }

    candidates: list[dict[str, Any]] = []
    for oid in sorted(per_organ):
        organ_waves = [w for w in wave_order if w in per_organ[oid]]
        trailing_zero = 0
        for wid in reversed(organ_waves):
            _inv, eff = per_organ[oid][wid]
            if eff > 0:
                break
            trailing_zero += 1
        if trailing_zero >= threshold:
            candidates.append(
                {
                    "organ_id": oid,
                    "consecutive_zero_effective_waves": trailing_zero,
                    "min_waves_required": threshold,
                    "waves_observed": organ_waves,
                    "total_invoked": sum(per_organ[oid][w][0] for w in organ_waves),
                    "total_effective": sum(per_organ[oid][w][1] for w in organ_waves),
                    "recommended_action": "borax_compost",
                    "reason": f"effective_zero_for_{trailing_zero}_real_tagged_waves",
                }
            )

    return {
        "quarantined": False,
        "quarantine_reason": None,
        "min_waves_required": threshold,
        "tagged_waves_count": len(wave_order),
        "tagged_waves": wave_order,
        "untagged_rows_ignored": untagged_ignored,
        "malformed_rows_quarantined": malformed_rows_quarantined,
        "candidates": candidates,
        "compost_ids": [c["organ_id"] for c in candidates],
    }
