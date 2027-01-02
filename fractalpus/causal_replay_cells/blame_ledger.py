"""Causal blame signatures, retire blame records, JSONL ledger IO, and self-test.

Pure Python 3.10+ standard library implementation (`python -I` compatible).
Extracted from `fractalpus/causal_replay.py` (SING-18B #9804).
"""

from __future__ import annotations

import hashlib
import importlib
import json
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.bus.causal_trace_reducer import (
    CausalNode,
    ExecutionDAG,
    LoggedTrace,
    _sanitize_value,
    _utc_now_iso,
    build_wave_execution_dag,
    sanitize_text,
)
from fractalpus.causal_replay_cells.scm_and_ope import (
    CausalSCM,
    DoublyRobustOPE,
    VouchContract,
)
from fractalpus.causal_replay_cells.squad_synergy import attribute_squad_synergy
from fractalpus.causal_replay_cells.wave_attribution import (
    attribute_wave_cohort,
    attribute_wave_outcome,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    normalize_signature_fragment as _normalize_signature_fragment_cell,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    or_blame_mechanism as _or_blame_mechanism,
)

__all__ = [
    "CAUSAL_BLAME_LEDGER_FILENAME",
    "CAUSAL_BLAME_SCHEMA_VERSION",
    "_HEX_ADDR_RE",
    "_LINE_NUM_RE",
    "_normalize_signature_fragment",
    "_run_self_test",
    "append_causal_blame_record",
    "build_retire_causal_blame_record",
    "compute_failure_signature",
    "load_causal_blame_records",
]


def _run_self_test() -> int:
    # 1. sanitize_text
    sanitized = sanitize_text(
        "C:\\" + "Users\\alice\\secret token=" + "ghp_" + "1234567890abcdef josh-p-dev/Fractalpus"
    )
    assert "alice" not in sanitized
    assert "ghp_1234567890abcdef" not in sanitized

    # 2. ExecutionDAG + cycle rejection + round-trip
    n1 = CausalNode("a", value=1.0)
    n2 = CausalNode("b", parents=("a",), mechanism=lambda p, _: p["a"] * 2.0, value=2.0)
    n3 = CausalNode("c", parents=("b",), mechanism=lambda p, _: p["b"] + 3.0, value=5.0)
    dag = ExecutionDAG(nodes={"a": n1, "b": n2, "c": n3}, trace_id="t1")
    assert dag.topological_order() == ["a", "b", "c"]
    assert ExecutionDAG.from_dict(dag.to_dict()).topological_order() == ["a", "b", "c"]

    cyclic = ExecutionDAG(
        nodes={
            "x": CausalNode("x", parents=("y",)),
            "y": CausalNode("y", parents=("x",)),
        }
    )
    try:
        cyclic.topological_order()
        raise AssertionError("Expected ValueError on cyclic DAG")
    except ValueError:
        pass

    # 3. CausalSCM intervene, counterfactual_replay, attribute_causal_blame
    cf = CausalSCM.counterfactual_replay(dag, do={"a": 0.0}, outcome_node="c")
    assert cf["counterfactual_outcome"] == 3.0
    assert cf["delta"] == -2.0
    blame = CausalSCM.attribute_causal_blame(dag, outcome_node="c")
    assert len(blame) == 2
    assert any(b.is_root_cause for b in blame)

    # 4. DoublyRobustOPE (confirmed + fail-closed ESS)
    traces = [
        LoggedTrace(
            trace_id=f"tr-{i}",
            context={"state": "s0"},
            action="new_policy",
            propensity=0.5,
            reward=1.0,
            outcome_pred=0.8,
        )
        for i in range(40)
    ]
    ope_ok = DoublyRobustOPE.evaluate_counterfactual_policy(
        traces, {"s0": "new_policy"}, min_ess=30.0, baseline_value=0.0
    )
    assert ope_ok.verdict == "CONFIRMED", f"Expected CONFIRMED, got {ope_ok}"

    ope_low_ess = DoublyRobustOPE.evaluate_counterfactual_policy(
        traces[:5], {"s0": "new_policy"}, min_ess=30.0
    )
    assert ope_low_ess.verdict == "INCONCLUSIVE"

    # 5. VouchContract + tamper detection
    contract = VouchContract.commit_prediction("p1", {"k": 1}, -100.0, -0.5, 0.2)
    receipt = VouchContract.audit_contract(
        contract, {"delta_tokens": -90.0, "delta_latency_s": -0.4, "delta_pass_rate": 0.2}
    )
    assert receipt.hash_verified and receipt.status == "VERIFIED"

    tampered = VouchContract(
        contract_id=contract.contract_id,
        policy_name=contract.policy_name,
        intervention=contract.intervention,
        predicted_delta_tokens=999.0,
        predicted_delta_latency_s=contract.predicted_delta_latency_s,
        predicted_delta_pass_rate=contract.predicted_delta_pass_rate,
        payload_hash=contract.payload_hash,
        created_at=contract.created_at,
    )
    tamper_receipt = VouchContract.audit_contract(tampered, {"delta_pass_rate": 0.2})
    assert not tamper_receipt.hash_verified and tamper_receipt.status == "TAMPERED"

    # 6. Wave Causal Replay Attribution Engine
    tok = "ghp_" + "1234567890abcdef"
    win_path = "C:\\" + "Users\\alice\\repo"
    wave_rec = {
        "wave_id": f"w7-{win_path}",
        "trace_id": "wave-tr-1",
        "task_complexity": "high",
        "decomposition_topology": "sharded_l3",
        "specialization_overlay": ["overlay_alpha", "overlay_beta"],
        "tool_reflex": "bad_reflex_x",
        "model_tier": "tier_high",
        "guard_policy": "strict_guard",
        "spurious_correlate": {"coffee_cups": 7, "weekday": "friday"},
        "outcome": 0.85,
        "baseline_outcome": 0.60,
        "cost_usd": 1.20,
        "baseline_cost_usd": 1.50,
        "factor_effects": {
            "specialization_overlay": 0.40,
            "decomposition_topology": 0.05,
            "tool_reflex": -0.20,
            "model_tier": 0.0,
            "guard_policy": 0.0,
        },
        "baseline_values": {
            "specialization_overlay": "none",
            "decomposition_topology": "default",
            "tool_reflex": "none",
            "model_tier": "tier_high",
            "guard_policy": "strict_guard",
            "coffee_cups": 0,
            "weekday": "monday",
        },
    }
    wave_dag = build_wave_execution_dag(wave_rec)
    topo_order = wave_dag.topological_order()
    assert topo_order.index("task_complexity") < topo_order.index("decomposition_topology")
    assert topo_order.index("decomposition_topology") < topo_order.index("specialization_overlay")
    assert topo_order.index("specialization_overlay") < topo_order.index("outcome")
    assert "coffee_cups" not in wave_dag.nodes["outcome"].parents
    assert "weekday" not in wave_dag.nodes["outcome"].parents
    # Verify zero indirect path from spurious correlates to outcome.
    cf_spurious = CausalSCM.counterfactual_replay(wave_dag, do={"coffee_cups": 0}, outcome_node="outcome")
    assert abs(float(cf_spurious["counterfactual_outcome"]) - 0.85) < 1e-9

    report = attribute_wave_outcome(wave_rec)
    assert report.report_sha256 == report.canonical_sha256()
    by_fid = {e.factor_id: e for e in report.attributions}
    assert by_fid["specialization_overlay"].direction == "win_driver"
    assert abs(by_fid["specialization_overlay"].shapley_value - 0.40) < 1e-9
    assert by_fid["tool_reflex"].direction == "regression_driver"
    assert abs(by_fid["tool_reflex"].shapley_value - (-0.20)) < 1e-9
    assert abs(by_fid["coffee_cups"].shapley_value) < 1e-9
    assert by_fid["coffee_cups"].direction == "neutral"
    assert abs(by_fid["weekday"].shapley_value) < 1e-9
    assert by_fid["weekday"].direction == "neutral"
    assert "overlay_alpha,overlay_beta" in report.top_win_drivers
    assert "bad_reflex_x" in report.top_regression_drivers
    rec_actions = {r["factor_kind"]: r["action"] for r in report.rsi_recommendations}
    assert rec_actions.get("specialization_overlay") == "promote_overlay"
    assert rec_actions.get("tool_reflex") == "quarantine_reflex"

    # Verify sanitization in to_rsi_evidence().
    private_repo = "josh-p-dev/" + "Fractalpus-private"
    dirty_rec = dict(wave_rec)
    dirty_rec["wave_id"] = f"wave-{win_path}-{tok}-{private_repo}"
    dirty_rec["specialization_overlay"] = f"ov-{tok}-{private_repo}"
    dirty_report = attribute_wave_outcome(dirty_rec)
    evidence = dirty_report.to_rsi_evidence()
    evidence_json = json.dumps(evidence)
    assert "alice" not in evidence_json
    assert tok not in evidence_json
    assert private_repo not in evidence_json
    assert "<PRIVATE_REPO>" in evidence_json

    # Verify attribute_wave_cohort aggregation.
    wave_rec_2 = dict(wave_rec)
    wave_rec_2["trace_id"] = "wave-tr-2"
    wave_rec_2["outcome"] = 0.90
    wave_rec_2["factor_effects"] = {
        "specialization_overlay": 0.30,
        "decomposition_topology": 0.10,
        "tool_reflex": -0.10,
        "model_tier": 0.0,
        "guard_policy": 0.0,
    }
    cohort = attribute_wave_cohort([wave_rec, wave_rec_2], wave_id="cohort-w7")
    assert cohort["record_count"] == 2
    assert cohort["wave_id"] == "cohort-w7"
    assert len(cohort["reports"]) == 2
    assert cohort["top_win_drivers"]
    assert cohort["top_regression_drivers"]
    assert cohort["top_win_drivers"][0]["name"] == "overlay_alpha,overlay_beta"
    assert abs(cohort["top_win_drivers"][0]["mean_shapley"] - 0.35) < 1e-9
    assert cohort["top_regression_drivers"][0]["name"] == "bad_reflex_x"
    assert abs(cohort["top_regression_drivers"][0]["mean_shapley"] - (-0.15)) < 1e-9

    # 7. Causal Squad Synergy Attribution
    solo_base = [
        {"arm": "generalist_matched_budget", "outcome": 0.50},
        {"arm": "generalist_matched_budget", "outcome": 0.50},
        {"member_id": "m_arch", "base_role": "architect", "overlay_id": "ov_arch", "outcome": 0.60},
        {"member_id": "m_impl", "base_role": "implementer", "overlay_id": "ov_impl", "outcome": 0.60},
    ]
    synergy_squad_recs = [
        {
            "squad_id": "squad-alpha",
            "outcome": 0.90,
            "members": [
                {"member_id": "m_arch", "base_role": "architect", "overlay_id": "ov_arch"},
                {"member_id": "m_impl", "base_role": "implementer", "overlay_id": "ov_impl"},
            ],
            "spurious_covariate": {"coffee_cups": 5},
        }
        for _ in range(3)
    ]
    syn_rep = attribute_squad_synergy(synergy_squad_recs, solo_base)
    assert syn_rep.squad_id == "squad-alpha"
    assert syn_rep.recommendation == "promote_squad"
    assert abs(syn_rep.synergy_delta - 0.30) < 1e-9
    assert abs(syn_rep.super_additive_synergy - 0.20) < 1e-9
    assert syn_rep.report_sha256 == syn_rep.canonical_sha256()
    assert set(syn_rep.synergy_drivers) == {"m_arch", "m_impl"}
    assert len(syn_rep.spurious_attributions) == 1
    assert syn_rep.spurious_attributions[0]["shapley_contribution"] == 0.0
    assert syn_rep.spurious_attributions[0]["counterfactual_drop_delta"] == 0.0
    assert syn_rep.spurious_attributions[0]["status"] == "spurious_neutral"

    # Regressing member -> prune_member
    solo_reg = solo_base + [
        {"member_id": "m_bad", "base_role": "critic", "overlay_id": "ov_bad", "outcome": 0.55},
    ]
    reg_squad_recs = [
        {
            "squad_id": "squad-beta",
            "outcome": 0.80,
            "members": [
                {"member_id": "m_arch", "base_role": "architect", "overlay_id": "ov_arch", "contribution_score": 0.25},
                {"member_id": "m_impl", "base_role": "implementer", "overlay_id": "ov_impl", "contribution_score": 0.20},
                {"member_id": "m_bad", "base_role": "critic", "overlay_id": "ov_bad", "contribution_score": -0.10},
            ],
        }
        for _ in range(3)
    ]
    reg_rep = attribute_squad_synergy(reg_squad_recs, solo_reg)
    assert reg_rep.recommendation == "prune_member"
    assert "m_bad" in reg_rep.regressing_members
    reg_by_id = {m.member_id: m for m in reg_rep.member_attributions}
    assert reg_by_id["m_bad"].status == "regressing"
    assert reg_by_id["m_bad"].shapley_contribution < -0.02
    assert reg_by_id["m_bad"].counterfactual_drop_delta > 0.02

    # Underperforming squad -> retire_squad
    under_recs = [
        {
            "squad_id": "squad-gamma",
            "outcome": 0.45,
            "members": [
                {"member_id": "m_arch", "base_role": "architect", "overlay_id": "ov_arch"},
                {"member_id": "m_impl", "base_role": "implementer", "overlay_id": "ov_impl"},
            ],
        }
        for _ in range(3)
    ]
    under_rep = attribute_squad_synergy(under_recs, solo_base)
    assert under_rep.recommendation == "retire_squad"
    assert under_rep.synergy_delta < -0.02

    # Sanitized to_rsi_evidence() redaction
    dirty_squad_recs = [
        {
            "squad_id": f"sq-{win_path}-{tok}-{private_repo}",
            "outcome": 0.90,
            "members": [
                {"member_id": f"m-{tok}", "base_role": "architect", "overlay_id": "ov_arch"},
                {"member_id": f"m-{private_repo}", "base_role": "implementer", "overlay_id": "ov_impl"},
            ],
        }
        for _ in range(3)
    ]
    dirty_syn = attribute_squad_synergy(dirty_squad_recs, solo_base)
    rsi_ev = dirty_syn.to_rsi_evidence()
    assert set(rsi_ev.keys()) >= {
        "squad_id",
        "recommendation",
        "synergy_delta",
        "super_additive_synergy",
        "synergy_drivers",
        "redundant_members",
        "regressing_members",
        "evidence_count",
        "report_sha256",
    }
    rsi_ev_json = json.dumps(rsi_ev)
    assert "alice" not in rsi_ev_json
    assert tok not in rsi_ev_json
    assert private_repo not in rsi_ev_json
    assert "<PRIVATE_REPO>" in rsi_ev_json
    assert rsi_ev["report_sha256"] == dirty_syn.report_sha256
    return 0


CAUSAL_BLAME_LEDGER_FILENAME = "causal_blame.jsonl"
_DEFAULT_LEDGER_FILENAME = CAUSAL_BLAME_LEDGER_FILENAME
CAUSAL_BLAME_SCHEMA_VERSION = "CausalBlameRecordV1"
_LINE_NUM_RE = re.compile(r":\d+\b|\bline\s+\d+\b", re.IGNORECASE)
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-f]+\b", re.IGNORECASE)


def _normalize_signature_fragment(text: str) -> str:
    return _normalize_signature_fragment_cell(text, sanitize_fn=sanitize_text)


def compute_failure_signature(
    *,
    failure_category: str,
    failure_source: str,
    error_signals: Sequence[Mapping[str, Any]] = (),
    command: str | None = None,
) -> str:
    """Compute a stable SHA-256 failure signature resilient to line/path churn."""
    sig_parts: list[str] = []
    has_specific_signal = False
    for sig in error_signals[:3]:
        if isinstance(sig, Mapping):
            kind = _normalize_signature_fragment(str(sig.get("kind", "")))
            summary = _normalize_signature_fragment(str(sig.get("summary", "")))
            if kind or summary:
                sig_parts.append(f"{kind}:{summary}")
                if kind and kind != "exit_code":
                    has_specific_signal = True
    if not has_specific_signal and command:
        sig_parts.append(f"cmd:{_normalize_signature_fragment(command)}")
    canonical = json.dumps(
        {
            "category": _normalize_signature_fragment(failure_category),
            "source": _normalize_signature_fragment(failure_source),
            "signals": sorted(set(sig_parts)),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return f"sig-{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:16]}"



def build_retire_causal_blame_record(
    *,
    conversation_id: str,
    wave_id: str = "",
    role: str = "coordinator",
    level: str = "L2",
    model: str = "",
    active_gear: str = "unknown",
    pr_number: int | None = None,
    candidate_sha: str = "",
    outcome_verified: bool = False,
    retirement_only: bool = False,
    verified_pass: bool = False,
    rolled_back: bool = False,
    merged: bool = False,
    ci_passed: bool | None = None,
    first_pass_ci: bool | None = None,
    independent_verifier_passed: bool | None = None,
    verifier_verdict: str = "",
    operational_credit: float = 0.0,
    decision_effect_state: str = "",
    decision_effect_enforced: bool = False,
    predicted_prob: float | None = None,
    failure_source: str = "retire",
    failure_category: str = "",
    error_signals: Sequence[Mapping[str, Any]] = (),
    blame_id: str | None = None,
) -> dict[str, Any]:
    """Attribute causal blame over a retired worker's ExecutionDAG using CausalSCM."""
    consumption_failed = bool(
        decision_effect_enforced and not rolled_back and float(operational_credit) <= 0.0
    )
    verifier_failed = verifier_verdict.upper() == "FAIL" or independent_verifier_passed is False
    ci_failed = bool(outcome_verified and (ci_passed is False or first_pass_ci is False))
    worker_failed = bool(outcome_verified and not verified_pass)
    is_defect = bool(
        rolled_back or verifier_failed or consumption_failed or (outcome_verified and not verified_pass)
    )
    defect_val = 1.0 if is_defect else 0.0

    # Active causal factors (1.0 = defect factor present, 0.0 = healthy).
    nodes: dict[str, CausalNode] = {
        "worker_execution": CausalNode(
            node_id="worker_execution",
            value=1.0 if (worker_failed and not (rolled_back or verifier_failed or consumption_failed)) else 0.0,
            metadata={"kind": "worker", "label": f"{role}:{active_gear}"},
        ),
        "ci_verification": CausalNode(
            node_id="ci_verification",
            value=1.0 if ci_failed else 0.0,
            metadata={"kind": "ci", "label": "ci_verification"},
        ),
        "independent_verifier": CausalNode(
            node_id="independent_verifier",
            value=1.0 if verifier_failed else 0.0,
            metadata={"kind": "verifier", "label": verifier_verdict or "independent_verifier"},
        ),
        "downstream_consumption": CausalNode(
            node_id="downstream_consumption",
            value=1.0 if consumption_failed else 0.0,
            metadata={"kind": "decision_effect", "label": decision_effect_state or "operational_credit"},
        ),
        "rollback_event": CausalNode(
            node_id="rollback_event",
            value=1.0 if rolled_back else 0.0,
            metadata={"kind": "rollback", "label": "rollback_event"},
        ),
    }
    outcome_parents = tuple(nodes.keys())
    nodes["outcome"] = CausalNode(
        node_id="outcome",
        parents=outcome_parents,
        mechanism=_or_blame_mechanism,
        value=defect_val,
        metadata={"kind": "outcome", "label": "verified_defect"},
    )
    rec_digest = hashlib.sha256(
        f"{conversation_id}:{wave_id}:{pr_number}:{candidate_sha}:{defect_val}:{consumption_failed}:{rolled_back}".encode()
    ).hexdigest()[:16]
    resolved_blame_id = blame_id or f"blame-{rec_digest}"
    dag = ExecutionDAG(nodes=nodes, trace_id=resolved_blame_id)
    scores = CausalSCM.attribute_causal_blame(
        dag,
        outcome_node="outcome",
        baseline_values={p: 0.0 for p in outcome_parents},
        failure_predicate=lambda v: float(v) > 0.0,
    )
    root_causes = [s.node_id for s in scores if s.is_root_cause]
    cf = CausalSCM.counterfactual_replay(
        dag,
        do={nid: 0.0 for nid in root_causes},
        outcome_node="outcome",
    )
    cf_reproduced = bool(
        is_defect
        and isinstance(cf.get("counterfactual_outcome"), (int, float))
        and float(cf["counterfactual_outcome"]) < defect_val
    )
    if not failure_category:
        if rolled_back:
            failure_category = "rollback"
        elif consumption_failed:
            failure_category = "unconsumed_decision_effect"
        elif verifier_failed:
            failure_category = "verifier_rejection"
        elif ci_failed:
            failure_category = "ci_failure"
        else:
            failure_category = "verified_outcome" if outcome_verified else "retirement_only"
    failure_sig = compute_failure_signature(
        failure_category=failure_category,
        failure_source=failure_source,
        error_signals=error_signals,
    )
    primary = scores[0] if scores and scores[0].responsibility > 0.0 else None
    score_dicts = [
        {
            "node_id": s.node_id,
            "responsibility": round(float(s.responsibility), 6),
            "shapley_value": round(float(s.shapley_value), 6),
            "interventional_delta": round(float(s.interventional_delta), 6),
            "is_root_cause": bool(s.is_root_cause),
        }
        for s in scores
    ]
    return {
        "schema_version": CAUSAL_BLAME_SCHEMA_VERSION,
        "blame_id": resolved_blame_id,
        "recorded_utc": _utc_now_iso(),
        "source": sanitize_text(failure_source),
        "conversation_id": sanitize_text(conversation_id),
        "wave_id": sanitize_text(wave_id),
        "role": sanitize_text(role),
        "level": sanitize_text(level),
        "model": sanitize_text(model),
        "active_gear": sanitize_text(active_gear),
        "pr_number": pr_number,
        "candidate_sha": sanitize_text(candidate_sha),
        "failure_category": sanitize_text(failure_category),
        "failure_signature": failure_sig,
        "outcome_verified": bool(outcome_verified),
        "retirement_only": bool(retirement_only),
        "verified_pass": bool(verified_pass and not consumption_failed and not rolled_back),
        "rolled_back": bool(rolled_back),
        "merged": bool(merged),
        "verifier_verdict": sanitize_text(verifier_verdict),
        "operational_credit": round(float(operational_credit), 6),
        "decision_effect_state": sanitize_text(decision_effect_state),
        "decision_effect_enforced": bool(decision_effect_enforced),
        "predicted_prob": float(predicted_prob) if predicted_prob is not None else None,
        "actual_defect": is_defect,
        "blame_scores": score_dicts,
        "root_causes": root_causes,
        "primary_blame_node": primary.node_id if primary is not None else "",
        "primary_blame_responsibility": round(float(primary.responsibility), 6) if primary is not None else 0.0,
        "counterfactual_reproduced": cf_reproduced,
        "counterfactual_delta": cf.get("delta"),
    }


def _resolve_ledger_filename() -> str:
    """Honor runtime monkeypatches on ``fractalpus.causal_replay`` or this cell."""
    facade = sys.modules.get("fractalpus.causal_replay")
    if facade is None:
        try:
            facade = importlib.import_module("fractalpus.causal_replay")
        except ImportError:
            facade = None
    if facade is not None:
        facade_val = getattr(facade, "CAUSAL_BLAME_LEDGER_FILENAME", None)
        if facade_val is not None and facade_val != _DEFAULT_LEDGER_FILENAME:
            return str(facade_val)
    return CAUSAL_BLAME_LEDGER_FILENAME


def append_causal_blame_record(
    ops_dir: Path | str,
    record: Mapping[str, Any],
    *,
    ledger_path: Path | str | None = None,
) -> Path:
    """Append a sanitized causal blame record to ``causal_blame.jsonl``."""
    target = (
        Path(ledger_path)
        if ledger_path is not None
        else (Path(ops_dir) / _resolve_ledger_filename())
    )
    sanitized = _sanitize_value(dict(record))
    try:
        from fractalpus.storage_io import locked_append_jsonl
    except ImportError:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(sanitized, sort_keys=True, ensure_ascii=False) + "\n")
    else:
        locked_append_jsonl(target, sanitized)
    return target


def load_causal_blame_records(
    ops_dir: Path | str,
    *,
    failure_signature: str | None = None,
    conversation_id: str | None = None,
    source: str | None = None,
    ledger_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Load causal blame records from ``causal_blame.jsonl`` skipping corrupt lines."""
    target = (
        Path(ledger_path)
        if ledger_path is not None
        else (Path(ops_dir) / _resolve_ledger_filename())
    )
    if not target.is_file():
        return []
    out: list[dict[str, Any]] = []
    for raw_line in target.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        if failure_signature is not None and row.get("failure_signature") != failure_signature:
            continue
        if conversation_id is not None and row.get("conversation_id") != conversation_id:
            continue
        if source is not None and row.get("source") != source:
            continue
        out.append(row)
    return out
