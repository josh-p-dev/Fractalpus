"""CAGE-CAL telemetry emission and amortized speciation/auto-evolve hooks."""
from __future__ import annotations

import json
import pathlib
import time
from typing import Any

from fractalpus.bus.retire_cells.common import (
    _SPECIATION_AMORTIZE_EVERY_N,
    _SPECIATION_AMORTIZE_INTERVAL_S,
    _log_degraded_hook,
    _read_json_dict_safe,
    _utc_now_iso,
)
from fractalpus.fs_atomic import atomic_write_json

def _emit_cage_cal_telemetry_on_retire(
    *,
    target_ops: pathlib.Path,
    cid: str,
    card: dict[str, Any],
    ctx: dict[str, Any],
    passed_flag: bool,
) -> bool:
    """If voter/verifier records exist in card or ctx, run CAGE-Cal & append ledger receipt."""
    if not target_ops.exists():
        return False
    raw_voters = (
        card.get("voter_records")
        or card.get("voters")
        or card.get("verifier_votes")
        or ctx.get("voter_records")
        or ctx.get("voters")
    )
    if not isinstance(raw_voters, list) or not raw_voters:
        return False

    from fractalpus.economics.cage_cal import (
        CommunicationEdge,
        VoterRecord,
        debias_communication_graph,
        evaluate_apsm_round,
    )

    voters: list[VoterRecord] = []
    for idx, item in enumerate(raw_voters):
        if isinstance(item, VoterRecord):
            voters.append(item)
            continue
        if not isinstance(item, dict):
            continue
        vid = str(item.get("voter_id") or item.get("id") or f"voter_{idx}").strip()
        pre_v = str(item.get("pre_vote") or item.get("vote") or ("pass" if passed_flag else "fail")).strip()
        post_v = str(item.get("post_vote") or item.get("vote") or pre_v).strip()
        pre_c = float(item.get("pre_confidence", item.get("confidence", 0.7)) or 0.7)
        post_c = float(item.get("post_confidence", item.get("confidence", pre_c)) or pre_c)
        pre_c = max(0.0, min(1.0, pre_c))
        post_c = max(0.0, min(1.0, post_c))
        ev_refs = item.get("evidence_refs") or ()
        if isinstance(ev_refs, str):
            ev_refs = (ev_refs,)
        voters.append(
            VoterRecord(
                voter_id=vid,
                pre_vote=pre_v,
                pre_confidence=pre_c,
                post_vote=post_v,
                post_confidence=post_c,
                model_family=str(item.get("model_family") or "default"),
                rationale=str(item.get("rationale") or ""),
                evidence_refs=tuple(str(x) for x in ev_refs if str(x).strip()),
            )
        )
    if not voters:
        return False

    raw_edges = (
        card.get("communication_edges")
        or card.get("edges")
        or ctx.get("communication_edges")
        or ctx.get("edges")
        or []
    )
    edges: list[CommunicationEdge] = []
    if isinstance(raw_edges, list):
        for edge in raw_edges:
            if isinstance(edge, CommunicationEdge):
                edges.append(edge)
                continue
            if not isinstance(edge, dict):
                continue
            spk = str(edge.get("speaker") or "").strip()
            lst = str(edge.get("listener") or "").strip()
            if not spk or not lst:
                continue
            w = max(0.0, min(1.0, float(edge.get("influence_weight", 1.0) or 1.0)))
            ev_refs = edge.get("evidence_refs") or ()
            if isinstance(ev_refs, str):
                ev_refs = (ev_refs,)
            edges.append(
                CommunicationEdge(
                    speaker=spk,
                    listener=lst,
                    influence_weight=w,
                    evidence_refs=tuple(str(x) for x in ev_refs if str(x).strip()),
                    message=str(edge.get("message") or ""),
                )
            )

    debias_res = debias_communication_graph(voters, edges, use_jev=False)
    outcome_choice = str(
        card.get("audited_outcome")
        or ctx.get("audited_outcome")
        or ("pass" if passed_flag else "fail")
    ).strip() or "pass"
    apsm_report = evaluate_apsm_round(
        voters,
        outcome_choice,
        weights=debias_res.voter_weights,
    )

    ledger_path = target_ops / "routing" / "cage_cal_ledger.jsonl"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    receipt = {
        "schema_version": "1.0",
        "recorded_utc": _utc_now_iso(),
        "conversation_id": cid,
        "voter_count": len(voters),
        "raw_post_winner": debias_res.raw_post_winner,
        "debiased_winner": debias_res.debiased_winner,
        "sycophancy_alert": bool(debias_res.sycophancy_alert),
        "flip_cascade_ratio": round(debias_res.flip_cascade_ratio, 6),
        "effective_independent_voters": round(debias_res.effective_independent_voters, 6),
        "audited_outcome": apsm_report.audited_outcome,
        "collective_utility": apsm_report.collective_utility,
        "ipw_brier": round(apsm_report.ipw_brier.ipw_brier, 6),
        "hajek_ipw_brier": round(apsm_report.ipw_brier.hajek_ipw_brier, 6),
    }
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(receipt, sort_keys=True, ensure_ascii=False) + "\n")
    return True


def _run_amortized_speciation_and_evolve(
    *,
    repo_root: pathlib.Path,
    target_ops: pathlib.Path,
    retired_count: int,
    ctx: dict[str, Any],
) -> tuple[bool, bool]:
    """Run maybe_auto_evolve_store and bounded/amortized run_speciation_cycle."""
    auto_evolve_ran = False
    speciation_ran = False
    if not target_ops.exists() or retired_count <= 0:
        return auto_evolve_ran, speciation_ran

    stamp_path = target_ops / "specialization" / ".speciation_amortize.json"
    stamp = _read_json_dict_safe(stamp_path)
    now_epoch = time.time()
    last_epoch = float(stamp.get("last_run_epoch") or 0.0)
    pending_retires = int(stamp.get("retires_since_run") or 0) + retired_count
    force_spec = bool(ctx.get("force_speciation", False))
    should_run = (
        force_spec
        or last_epoch <= 0.0
        or (now_epoch - last_epoch) >= _SPECIATION_AMORTIZE_INTERVAL_S
        or pending_retires >= _SPECIATION_AMORTIZE_EVERY_N
    )
    if not should_run:
        try:
            atomic_write_json(
                stamp_path,
                {
                    "last_run_epoch": last_epoch,
                    "last_run_utc": str(stamp.get("last_run_utc") or ""),
                    "retires_since_run": pending_retires,
                },
            )
        except Exception as exc:
            _log_degraded_hook("speciation_amortize_stamp", exc, ops_dir=target_ops)
        return auto_evolve_ran, speciation_ran

    try:
        from fractalpus.roles.evolver import maybe_evolve_roles

        maybe_evolve_roles(repo_root)
        auto_evolve_ran = True
    except (OSError, ValueError, TypeError, ImportError) as exc:
        _log_degraded_hook("roles.evolver.maybe_evolve_roles", exc, ops_dir=target_ops)

    try:
        from fractalpus.roles.outcomes import auto_evolve_trigger

        auto_evolve_trigger(repo_root, min_new_events=1, run_live_evolution=True)
        auto_evolve_ran = True
    except (OSError, ValueError, TypeError, ImportError, RuntimeError) as exc:
        _log_degraded_hook("roles.outcomes.auto_evolve_trigger", exc, ops_dir=target_ops)

    try:
        from fractalpus.squads.speciation_engine import run_speciation_cycle

        run_speciation_cycle(repo_root, use_jev=False, persist=True)
        speciation_ran = True
        atomic_write_json(
            stamp_path,
            {
                "last_run_epoch": now_epoch,
                "last_run_utc": _utc_now_iso(),
                "retires_since_run": 0,
            },
        )
    except Exception as exc:
        _log_degraded_hook("speciation_engine", exc, ops_dir=target_ops)

    return auto_evolve_ran, speciation_ran
