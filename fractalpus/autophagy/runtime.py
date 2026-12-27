"""Active autophagy runtime for read-only organ ROI scoring from the capability ledger."""

from __future__ import annotations

from collections.abc import Mapping
import json
import math
from pathlib import Path
from typing import Any

from fractalpus.consolidation.autophagy import (
    extract_wave_id,
    has_canary_verification,
    has_observed_benefit,
    is_live_autophagy_event,
    is_prevention_guard,
)
from fractalpus.effective_work import observed_savings
from fractalpus.octopus_brain.ledger import reported_organ_savings

__all__ = ["score_organ_roi_from_ledger"]

_ORGAN_ID = "autophagy"
_LEDGER_REL_PATH = Path(".ops") / "capability_ledger.jsonl"
_LIVE_PROVENANCE_SOURCES = frozenset({"live", "live_execution"})
_NON_ORGAN_CAPABILITY_KINDS = frozenset({"smartscript", "skill", "mcp_tool", "command"})


_NUMERIC_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "ms_saved": ("ms_saved", "saved_ms"),
    "saved_ms": ("saved_ms", "ms_saved"),
    "tokens_saved_est": ("tokens_saved_est", "tokens_saved", "saved_tokens"),
    "tokens_saved": ("tokens_saved", "saved_tokens", "tokens_saved_est"),
}


def _extract_numeric(record: dict[str, Any], key: str) -> float | None:
    """Extract a finite non-boolean numeric value from measured_benefit, detail, provenance, or top-level record."""
    detail = record.get("detail")
    prov = record.get("provenance")
    containers: list[Mapping[str, Any]] = []
    for base in (detail, prov, record):
        if isinstance(base, Mapping):
            mb = base.get("measured_benefit")
            if isinstance(mb, Mapping):
                containers.append(mb)
    for base in (detail, prov, record):
        if isinstance(base, Mapping):
            containers.append(base)
    candidate_keys = _NUMERIC_KEY_ALIASES.get(key, (key,))
    for container in containers:
        for cand in candidate_keys:
            if cand not in container:
                continue
            raw = container[cand]
            if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float)):
                continue
            val = float(raw)
            if math.isfinite(val):
                return val
    return None


def _is_non_live_or_synthetic(record: Mapping[str, Any]) -> bool:
    """Return True when a ledger record is explicitly marked synthetic/non-live."""
    prov = record.get("provenance")
    prov_dict = prov if isinstance(prov, Mapping) else None
    detail = record.get("detail")
    detail_dict = detail if isinstance(detail, Mapping) else None
    for container in (record, prov_dict, detail_dict):
        if isinstance(container, Mapping):
            if any(container.get(flag) for flag in ("dry_run", "fixture", "synthetic_test")):
                return True
    source = prov_dict.get("source") if isinstance(prov_dict, Mapping) else prov
    if isinstance(source, str):
        norm = source.strip().lower()
        if norm and norm not in _LIVE_PROVENANCE_SOURCES:
            return True
    return False


def score_organ_roi_from_ledger(
    repo_root: Path | str,
    *,
    min_observation_waves: int = 1,
    execution_id: str = "",
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Compute read-only per-organ ROI scores from ``.ops/capability_ledger.jsonl``.

    Reads the ledger *before* emitting autophagy's own event(s) so self-emissions
    never inflate the observed metrics for this invocation. Never deletes or
    modifies any source files.

    Wave counting uses real distinct ``wave_id`` values via the shared SSOT
    ``extract_wave_id`` helper (never raw ``execution_id``), and Bucket-A
    prevention guards are strictly exempt from 0-effective compost recommendations.
    """
    root = Path(repo_root)
    ledger_path = root / _LEDGER_REL_PATH
    min_waves = max(1, int(min_observation_waves))

    raw_stats: dict[str, dict[str, Any]] = {}
    all_waves: set[str] = set()
    untagged_records_skipped = 0
    legacy_tokens = 0
    legacy_ms = 0.0

    if ledger_path.is_file():
        try:
            content = ledger_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            content = ""

        for raw_line in content.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(record, dict):
                continue

            live = is_live_autophagy_event(record)
            prov = record.get("provenance")
            prov_source = prov.get("source") if isinstance(prov, Mapping) else prov
            if (prov_source and not live) or _is_non_live_or_synthetic(record):
                continue

            kind_norm = str(record.get("kind") or "").strip().lower()
            if kind_norm in _NON_ORGAN_CAPABILITY_KINDS:
                continue

            cap_raw = record.get("capability_id") or record.get("organ_id")
            if not isinstance(cap_raw, str):
                continue
            cap_id = cap_raw.strip().removeprefix("organ:").strip()
            if not cap_id:
                continue

            wave_id = extract_wave_id(record)
            if not wave_id:
                untagged_records_skipped += 1
                # Pre-schema ledgers duplicated estimates on both lifecycle
                # rows. Retain their report totals without creating a wave,
                # scoring an organ, or treating estimates as measurements.
                if "schema_version" not in record and "provenance" not in record:
                    tokens, ms = reported_organ_savings(record)
                    legacy_tokens += tokens
                    legacy_ms += ms
                continue

            entry = raw_stats.setdefault(
                cap_id,
                {
                    "invoked": 0,
                    "effective": 0,
                    "tokens_saved_est": 0,
                    "ms_saved": 0.0,
                    "waves": set(),
                    "is_prevention_guard": False,
                    "canary_verified": False,
                },
            )
            if is_prevention_guard(cap_id, record):
                entry["is_prevention_guard"] = True
            if live and has_canary_verification(record):
                entry["canary_verified"] = True

            entry["waves"].add(wave_id)
            all_waves.add(wave_id)

            state = str(record.get("state") or record.get("stage") or "").strip().lower()
            if state == "invoked":
                entry["invoked"] += 1
            elif state == "effective" and live and has_observed_benefit(record):
                entry["effective"] += 1
                savings = observed_savings(record)
                has_mb = any(
                    isinstance(c, Mapping) and "measured_benefit" in c
                    for c in (record, record.get("detail"), record.get("provenance"))
                )
                if "tokens_saved" in savings:
                    entry["tokens_saved_est"] += max(0, int(savings["tokens_saved"]))
                elif not has_mb:
                    tok_est = _extract_numeric(record, "tokens_saved_est")
                    if tok_est is not None and tok_est > 0:
                        entry["tokens_saved_est"] += max(0, int(tok_est))
                if "saved_ms" in savings:
                    entry["ms_saved"] += max(0.0, float(savings["saved_ms"]))

    observation_waves_seen = len(all_waves)
    eligible_for_pruning = observation_waves_seen >= min_waves

    organ_scores: dict[str, dict[str, Any]] = {}
    compost_recommendations: list[dict[str, Any]] = []
    keep_organs: list[str] = []
    protected_prevention_guards: list[str] = []

    for cap_id in sorted(raw_stats):
        stats = raw_stats[cap_id]
        invoked = int(stats["invoked"])
        effective_count = int(stats["effective"])
        effective_rate = round(effective_count / invoked, 4) if invoked > 0 else 0.0
        wave_ids = sorted(stats["waves"])
        obs_waves = len(wave_ids)
        tokens_val = int(stats["tokens_saved_est"])
        ms_val = float(stats["ms_saved"])
        is_guard = bool(stats["is_prevention_guard"]) or is_prevention_guard(cap_id)

        if is_guard:
            protected_prevention_guards.append(cap_id)
            organ_class = "prevention_guard"
            status = "protected_prevention_guard"
            canary_ok = bool(stats["canary_verified"])
            note = (
                f"Prevention guard {cap_id!r} is exempt from 0-effective Borax compost; "
                f"evaluated on eligible_exposure_count={invoked} and synthetic canary catch "
                f"(canary_verified={canary_ok})."
            )
            organ_scores[cap_id] = {
                "organ_class": organ_class,
                "invoked": invoked,
                "eligible_exposure_count": invoked,
                "effective": effective_count,
                "effective_rate": effective_rate,
                "canary_verified": canary_ok,
                "compost_candidate": False,
                "tokens_saved_est": tokens_val,
                "ms_saved": ms_val,
                "observation_waves": obs_waves,
                "wave_ids": wave_ids,
                "status": status,
                "note": note,
            }
            continue

        organ_class = "productivity_organ"
        if effective_count > 0:
            keep_organs.append(cap_id)
            status = "keep"
            note = f"Organ {cap_id!r} recorded {effective_count} effective receipt(s)."
        elif not eligible_for_pruning or obs_waves < min_waves:
            status = "insufficient_observation_waves"
            note = (
                f"Only {obs_waves}/{min_waves} observation wave(s) seen "
                f"(global={observation_waves_seen}/{min_waves}); pruning deferred."
            )
        elif invoked > 0:
            status = "review_for_compost"
            note = (
                f"Organ {cap_id!r} was invoked {invoked} time(s) across "
                f"{obs_waves} wave(s) with 0 effective receipts."
            )
            compost_recommendations.append(
                {
                    "capability_id": cap_id,
                    "organ_class": organ_class,
                    "action": "review_for_compost",
                    "read_only": True,
                    "invoked": invoked,
                    "effective": effective_count,
                    "observation_waves": obs_waves,
                    "wave_ids": wave_ids,
                    "reason": note,
                }
            )
        else:
            status = "unobserved"
            note = f"Organ {cap_id!r} has 0 invoked and 0 effective receipts."

        organ_scores[cap_id] = {
            "organ_class": organ_class,
            "invoked": invoked,
            "effective": effective_count,
            "effective_rate": effective_rate,
            "compost_candidate": status == "review_for_compost",
            "tokens_saved_est": tokens_val,
            "ms_saved": ms_val,
            "observation_waves": obs_waves,
            "wave_ids": wave_ids,
            "status": status,
            "note": note,
        }

    tokens_saved_est = legacy_tokens + sum(s["tokens_saved_est"] for s in organ_scores.values())
    ms_saved = legacy_ms + sum(s["ms_saved"] for s in organ_scores.values())
    effective = any(cap_id != _ORGAN_ID for cap_id in organ_scores)

    if emit_ledger:
        from fractalpus.octopus_brain.ledger import record_organ_result

        record_organ_result(
            root,
            capability_id=_ORGAN_ID,
            execution_id=execution_id,
            effective=effective,
        )

    return {
        "organ": _ORGAN_ID,
        "observation_waves_seen": observation_waves_seen,
        "eligible_for_pruning": eligible_for_pruning,
        "untagged_records_skipped": untagged_records_skipped,
        "organ_scores": organ_scores,
        "compost_recommendations": compost_recommendations,
        "keep_organs": keep_organs,
        "protected_prevention_guards": protected_prevention_guards,
        "tokens_saved_est": tokens_saved_est,
        "ms_saved": ms_saved,
        "effective": effective,
    }
