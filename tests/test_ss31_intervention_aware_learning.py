"""Behavioral contract tests for SS-31 intervention-aware learning (#3114)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.eval.consequential_perturbation import score_intervention_outcome
from fractalpus.eval.intervention_telemetry import (
    InterventionRecord,
    compute_intervention_metrics,
    evaluate_intervention_record,
    query_interventions,
    record_intervention,
    resolve_interventions_path,
)
from fractalpus.routing.intervention_credit import (
    apply_intervention_credit_to_bandit,
    load_trust_store,
    on_lane_retire_record_intervention_credit,
    rerank_cone_scars_with_intervention_trust,
    resolve_escalations_path,
    save_trust_store,
    update_scar_and_routing_trust,
    update_scar_and_routing_trust_batch,
)
from fractalpus.routing.thompson_bandit import (
    BanditContextKey,
    ContextualThompsonBandit,
)


def test_reuses_score_intervention_outcome_without_drift() -> None:
    cases = [
        (True, True, "pass", 0.90),
        (True, True, "fail", 0.85),
        (True, False, "fail", 0.88),
        (True, False, "pass", 0.80),
        (False, False, "pass", 0.10),
        (False, False, "fail", 0.20),
        (False, True, "pass", 0.30),
        (False, True, "fail", 0.25),
    ]
    for warning_issued, plan_delta, outcome, risk in cases:
        direct = score_intervention_outcome(
            predicted_risk=risk,
            intervention_taken=bool(warning_issued and plan_delta),
            final_outcome=outcome,
        )
        via_telemetry = evaluate_intervention_record(
            warning_issued=warning_issued,
            plan_delta_detected=plan_delta,
            outcome=outcome,
            predicted_risk=risk,
        )
        assert via_telemetry == direct


def test_atomic_jsonl_emit_query_and_corrupt_line_resilience(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    r1 = record_intervention(
        warning_id="scar-alpha",
        warning_source="memory_cone",
        warning_issued=True,
        plan_delta_detected=True,
        outcome="pass",
        lane_cid="lane-1",
        timestamp_utc="2026-12-27T10:00:00Z",
        context={"gear": "high"},
        ops_dir=ops_dir,
    )
    record_intervention(
        warning_id="scar-beta",
        warning_source="hook",
        warning_issued=True,
        plan_delta_detected=False,
        outcome="fail",
        lane_cid="lane-2",
        timestamp_utc="2026-12-27T11:00:00Z",
        ops_dir=ops_dir,
    )
    ledger = resolve_interventions_path(ops_dir=ops_dir)
    assert ledger.is_file()

    assert r1.credit_class == "prevented_failure_positive_intervention"
    assert r1.should_penalize_predictor is False
    assert r1.intervention_effective is True

    all_rows = query_interventions(ops_dir=ops_dir)
    assert len(all_rows) == 2

    cone_only = query_interventions(warning_source="memory_cone", ops_dir=ops_dir)
    assert [r.warning_id for r in cone_only] == ["scar-alpha"]

    since_filtered = query_interventions(since_utc="2026-12-27T10:30:00Z", ops_dir=ops_dir)
    assert [r.warning_id for r in since_filtered] == ["scar-beta"]

    limited = query_interventions(limit=1, ops_dir=ops_dir)
    assert [r.warning_id for r in limited] == ["scar-beta"]

    # Fail-closed contract (PR #6559): invalid JSON raises ValueError, non-object JSON raises TypeError.
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write("{not-valid-json\n")
    with pytest.raises(ValueError, match="Malformed intervention telemetry line"):
        query_interventions(ops_dir=ops_dir)

    ledger.write_text("[]\n", encoding="utf-8")
    with pytest.raises(TypeError, match="expected JSON object"):
        query_interventions(ops_dir=ops_dir)


def test_metrics_separate_predictive_accuracy_from_intervention_effectiveness(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    # 3 prevented disasters: warning -> plan_delta=True -> pass
    for i in range(3):
        record_intervention(
            warning_id="scar-prevent",
            warning_source="memory_cone",
            warning_issued=True,
            plan_delta_detected=True,
            outcome="pass",
            lane_cid=f"prevent-{i}",
            ops_dir=ops_dir,
        )
    # 1 insufficient intervention: warning -> plan_delta=True -> fail
    record_intervention(
        warning_id="scar-prevent",
        warning_source="memory_cone",
        warning_issued=True,
        plan_delta_detected=True,
        outcome="fail",
        lane_cid="insuff-0",
        ops_dir=ops_dir,
    )
    # 1 unheeded warning failure (TP) and 1 clean run (TN)
    record_intervention(
        warning_id="scar-unheeded",
        warning_source="hook",
        warning_issued=True,
        plan_delta_detected=False,
        outcome="fail",
        lane_cid="unheeded-0",
        ops_dir=ops_dir,
    )
    record_intervention(
        warning_id="scar-clean",
        warning_source="routing_advisory",
        warning_issued=False,
        plan_delta_detected=False,
        outcome="pass",
        lane_cid="clean-0",
        ops_dir=ops_dir,
    )

    metrics = compute_intervention_metrics(ops_dir=ops_dir)
    # Prevented disasters MUST NOT appear as false positives or reduce predictive_accuracy.
    assert metrics.prevented_disasters == 3
    assert metrics.false_positives_no_intervention == 0
    assert metrics.false_positive_rate_unintervened == 0.0
    assert metrics.predictive_accuracy == 1.0
    assert metrics.predictive_denominator == 2
    assert metrics.intervention_effectiveness == pytest.approx(0.75)
    assert metrics.intervention_denominator == 4
    assert "memory_cone" in metrics.by_warning_source


def test_prevented_disaster_strictly_increases_trust_and_routing_prior() -> None:
    store: dict[str, object] = {}
    rec = InterventionRecord.from_mapping(
        {
            "warning_id": "scar-critical-db",
            "warning_source": "memory_cone",
            "warning_issued": True,
            "plan_delta_detected": True,
            "outcome": "pass",
            "lane_cid": "lane-save-1",
            "timestamp_utc": "2026-12-27T12:00:00Z",
        }
    )
    res = update_scar_and_routing_trust(rec, trust_store=store)  # type: ignore[arg-type]
    assert res.credit_class == "prevented_failure_positive_intervention"
    assert res.trust_weight_after > res.trust_weight_before
    assert res.risk_priority_after > res.risk_priority_before
    assert res.routing_prior_alpha_delta > 0.0
    assert res.routing_prior_beta_delta == 0.0
    assert res.decayed_noisy_alarm is False
    assert res.state.prevented_disaster_count == 1


def test_ignored_warning_failure_preserves_high_priority_and_logs_escalation(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    rec = InterventionRecord.from_mapping(
        {
            "warning_id": "scar-ignored-timeout",
            "warning_source": "hook",
            "warning_issued": True,
            "plan_delta_detected": False,
            "outcome": "fail",
            "lane_cid": "lane-boom-1",
            "timestamp_utc": "2026-12-27T12:30:00Z",
        }
    )
    res = update_scar_and_routing_trust(rec, ops_dir=ops_dir, persist=True)
    assert res.credit_class == "true_positive_unheeded_warning"
    assert res.risk_priority_after >= 1.25
    assert res.risk_priority_after > res.risk_priority_before
    assert res.escalation_logged is True
    assert res.state.unheeded_failure_count == 1
    assert len(res.state.escalations) == 1

    esc_path = resolve_escalations_path(ops_dir=ops_dir)
    assert esc_path.is_file()
    lines = [json.loads(line) for line in esc_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0]["warning_id"] == "scar-ignored-timeout"
    assert lines[0]["lane_cid"] == "lane-boom-1"


def test_noisy_alarm_decays_only_after_repeated_harmless_ignores_and_never_after_save() -> None:
    store = {}
    noisy_rec = {
        "warning_id": "scar-noisy",
        "warning_source": "routing_advisory",
        "warning_issued": True,
        "plan_delta_detected": False,
        "outcome": "pass",
        "lane_cid": "lane-noisy",
        "timestamp_utc": "2026-12-27T13:00:00Z",
    }
    # First 2 harmless ignores do not decay yet.
    r1 = update_scar_and_routing_trust(noisy_rec, trust_store=store)
    r2 = update_scar_and_routing_trust(noisy_rec, trust_store=store)
    assert r1.decayed_noisy_alarm is False
    assert r2.decayed_noisy_alarm is False
    assert r2.trust_weight_after == r1.trust_weight_before

    # 3rd consecutive harmless ignore gently decays noisy-alarm weight.
    r3 = update_scar_and_routing_trust(noisy_rec, trust_store=store)
    assert r3.decayed_noisy_alarm is True
    assert r3.trust_weight_after < r3.trust_weight_before

    # A warning that previously prevented a disaster MUST NEVER decay from later harmless ignores.
    saved_id = "scar-hero"
    update_scar_and_routing_trust(
        {
            "warning_id": saved_id,
            "warning_source": "memory_cone",
            "warning_issued": True,
            "plan_delta_detected": True,
            "outcome": "pass",
            "lane_cid": "lane-hero-save",
            "timestamp_utc": "2026-12-27T13:05:00Z",
        },
        trust_store=store,
    )
    hero_trust_after_save = store[saved_id].trust_weight
    for i in range(5):
        res = update_scar_and_routing_trust(
            {
                "warning_id": saved_id,
                "warning_source": "memory_cone",
                "warning_issued": True,
                "plan_delta_detected": False,
                "outcome": "pass",
                "lane_cid": f"lane-hero-ignore-{i}",
                "timestamp_utc": f"2026-12-27T13:1{i}:00Z",
            },
            trust_store=store,
        )
        assert res.decayed_noisy_alarm is False
        assert res.trust_weight_after == hero_trust_after_save


def test_counterfactual_trace_replay_beats_naive_false_positive_learner() -> None:
    """Replay a mixed trace showing SS-31 credits prevented disasters vs naive penalty."""
    trace = [
        # Prevented disasters: naive sees warning+pass => FP penalty!
        {"warning_id": "scar-auth", "warning_source": "hook", "warning_issued": True, "plan_delta_detected": True, "outcome": "pass", "lane_cid": "c1", "timestamp_utc": "2026-12-27T14:00:00Z"},
        {"warning_id": "scar-auth", "warning_source": "hook", "warning_issued": True, "plan_delta_detected": True, "outcome": "pass", "lane_cid": "c2", "timestamp_utc": "2026-12-27T14:01:00Z"},
        # Unheeded failure: both agree predictor was right.
        {"warning_id": "scar-auth", "warning_source": "hook", "warning_issued": True, "plan_delta_detected": False, "outcome": "fail", "lane_cid": "c3", "timestamp_utc": "2026-12-27T14:02:00Z"},
        # Repeated harmless noise on a different warning.
        {"warning_id": "scar-noise", "warning_source": "routing_advisory", "warning_issued": True, "plan_delta_detected": False, "outcome": "pass", "lane_cid": "c4", "timestamp_utc": "2026-12-27T14:03:00Z"},
        {"warning_id": "scar-noise", "warning_source": "routing_advisory", "warning_issued": True, "plan_delta_detected": False, "outcome": "pass", "lane_cid": "c5", "timestamp_utc": "2026-12-27T14:04:00Z"},
        {"warning_id": "scar-noise", "warning_source": "routing_advisory", "warning_issued": True, "plan_delta_detected": False, "outcome": "pass", "lane_cid": "c6", "timestamp_utc": "2026-12-27T14:05:00Z"},
    ]

    naive_fp_count = sum(
        1 for row in trace if row["warning_issued"] and row["outcome"] == "pass"
    )
    assert naive_fp_count == 5  # Naive wrongly penalizes the 2 prevented disasters!

    metrics = compute_intervention_metrics(trace)
    assert metrics.prevented_disasters == 2
    assert metrics.false_positives_no_intervention == 3
    assert metrics.intervention_effectiveness == 1.0

    _, store = update_scar_and_routing_trust_batch(trace)
    assert store["scar-auth"].trust_weight > 1.0
    assert store["scar-noise"].trust_weight < 1.0


def test_autonomic_bridges_bandit_cone_and_retire(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    bandit = ContextualThompsonBandit(ops_dir=ops_dir)
    ctx_key = BanditContextKey(
        level="l3",
        role="builder",
        complexity_bucket="high",
        repo_stack="python",
    )
    base_alpha = bandit._get_or_create_posterior(ctx_key, "high").alpha

    retire_receipt = on_lane_retire_record_intervention_credit(
        lane_cid="retire-lane-1",
        outcome="pass",
        warnings=[
            {
                "warning_id": "scar-cone-win",
                "warning_source": "memory_cone",
                "warning_issued": True,
                "plan_delta_detected": True,
            }
        ],
        context={
            "gear": "high",
            "level": "l3",
            "role": "builder",
            "complexity_bucket": "high",
            "repo_stack": "python",
        },
        ops_dir=ops_dir,
        bandit=bandit,
    )
    assert retire_receipt["recorded_count"] == 1
    assert retire_receipt["bandit_adjustments"] == 1
    assert bandit._get_or_create_posterior(ctx_key, "high").alpha > base_alpha

    # Direct bandit bridge idempotently reads persisted ledger as well.
    bridge_res = apply_intervention_credit_to_bandit(
        bandit,
        ops_dir=ops_dir,
        context_defaults={
            "gear": "high",
            "level": "l3",
            "role": "builder",
            "complexity_bucket": "high",
            "repo_stack": "python",
        },
    )
    assert bridge_res["records_processed"] == 1
    assert bridge_res["total_alpha_delta"] > 0.0

    # Cone reranker promotes scar with prevented-disaster credit over equal-base neutral scar.
    store = load_trust_store(ops_dir=ops_dir)
    reranked = rerank_cone_scars_with_intervention_trust(
        [
            {"id": "scar-neutral", "score": 1.0},
            {"id": "scar-cone-win", "score": 1.0},
        ],
        trust_store=store,
    )
    assert [h["id"] for h in reranked] == ["scar-cone-win", "scar-neutral"]
    assert reranked[0]["effective_score"] > reranked[1]["effective_score"]

    # Persistence round-trip.
    saved_path = save_trust_store(store, ops_dir=ops_dir)
    assert saved_path.is_file()
    reloaded = load_trust_store(ops_dir=ops_dir)
    assert reloaded["scar-cone-win"].prevented_disaster_count == 1
    assert reloaded["scar-cone-win"].trust_weight == store["scar-cone-win"].trust_weight


def test_live_cli_command_entrypoint_record_metrics_and_trust(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse

    from fractalpus.commands import discover_commands, get_command_spec

    discover_commands()
    spec = get_command_spec("intervention-credit")
    assert spec is not None
    assert spec.name == "intervention-credit"
    assert spec.handler is not None
    handler = spec.handler

    ops_dir = tmp_path / ".ops"

    rc = handler(
        argparse.Namespace(
            intervention_cmd="record",
            warning_id="scar-cli-save",
            warning_source="hook",
            warning_issued=True,
            plan_delta_detected=True,
            outcome="pass",
            lane_cid="cli-lane-1",
            predicted_risk=0.9,
            update_trust=True,
            ops_dir=str(ops_dir),
            json=False,
        )
    )
    assert rc == 0
    rec_payload = json.loads(capsys.readouterr().out)
    assert rec_payload["record"]["credit_class"] == "prevented_failure_positive_intervention"
    assert rec_payload["credit_update"]["trust_weight_after"] > 1.0

    rc_metrics = handler(
        argparse.Namespace(
            intervention_cmd="metrics",
            warning_id=None,
            warning_source=None,
            ops_dir=str(ops_dir),
            json=False,
        )
    )
    assert rc_metrics == 0
    metrics_payload = json.loads(capsys.readouterr().out)
    assert metrics_payload["metrics"]["prevented_disasters"] == 1
    assert metrics_payload["metrics"]["false_positives_no_intervention"] == 0
    assert metrics_payload["metrics"]["intervention_effectiveness"] == 1.0

    rc_trust = handler(
        argparse.Namespace(
            intervention_cmd="trust",
            replay=True,
            ops_dir=str(ops_dir),
            json=False,
        )
    )
    assert rc_trust == 0
    trust_payload = json.loads(capsys.readouterr().out)
    assert trust_payload["replay_count"] == 1
    assert trust_payload["warnings"]["scar-cli-save"]["prevented_disaster_count"] == 1


def test_routing_and_cli_modules_import_without_repo_root_scripts_package(
    tmp_path: Path,
) -> None:
    """B3B-17: routing and CLI modules must not rely on bare `scripts.*` imports."""
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parent.parent
    probe = """
import importlib
import json
import os
import sys

repo_root_raw = sys.argv[1]
repo_root = os.path.normcase(os.path.realpath(repo_root_raw))
# Bind `fractalpus` from this checkout (not an older site-packages wheel),
# then immediately strip repo_root and "" from sys.path before loading submodules.
sys.path.insert(0, repo_root_raw)
import fractalpus  # noqa: E402, F401
expected_pkg = os.path.normcase(os.path.realpath(os.path.join(repo_root_raw, "fractalpus")))
actual_pkg = os.path.normcase(os.path.realpath(os.path.dirname(fractalpus.__file__ or "")))
assert actual_pkg == expected_pkg, f"Expected {expected_pkg}, got {actual_pkg}"

for mod_name in [k for k in list(sys.modules) if k == "scripts" or k.startswith("scripts.")]:
    del sys.modules[mod_name]
sys.path[:] = [
    entry
    for entry in sys.path
    if entry != "" and os.path.normcase(os.path.realpath(entry)) != repo_root
]
assert "scripts" not in sys.modules

for mod_name in (
    "fractalpus.commands.intervention_credit_cmd",
    "fractalpus.routing.canonical_router",
    "fractalpus.commands.cli_cells.cascade_router_cell",
    "fractalpus.routing.speculative_cascade.router",
):
    importlib.import_module(mod_name)

assert "scripts.config_loader" not in sys.modules
if "scripts" in sys.modules:
    # A `try: from scripts.summary_emitter` fallback in config_loader.py can bind
    # an unrelated namespace package (e.g. win32/scripts); ensure it is NOT repo scripts/.
    scripts_mod = sys.modules["scripts"]
    scripts_paths = [
        os.path.normcase(os.path.realpath(p))
        for p in getattr(scripts_mod, "__path__", ())
    ]
    repo_scripts = os.path.normcase(os.path.realpath(os.path.join(repo_root_raw, "scripts")))
    assert repo_scripts not in scripts_paths, f"Repo scripts loaded: {scripts_paths}"
from fractalpus.routing._model_slugs import (
    MODEL_SLUG_GEMINI_4_NEON_HIGH,
    MODEL_SLUG_JEV_1_16_0,
)

assert isinstance(MODEL_SLUG_JEV_1_16_0, str) and MODEL_SLUG_JEV_1_16_0.strip()
assert isinstance(MODEL_SLUG_GEMINI_4_NEON_HIGH, str) and MODEL_SLUG_GEMINI_4_NEON_HIGH.strip()
print(
    json.dumps(
        {
            "MODEL_SLUG_JEV_1_16_0": MODEL_SLUG_JEV_1_16_0,
            "MODEL_SLUG_GEMINI_4_NEON_HIGH": MODEL_SLUG_GEMINI_4_NEON_HIGH,
        }
    )
)
"""
    proc = subprocess.run(
        [sys.executable, "-c", probe, str(repo_root)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
    payload = json.loads(proc.stdout.strip())
    assert payload["MODEL_SLUG_JEV_1_16_0"]
    assert payload["MODEL_SLUG_GEMINI_4_NEON_HIGH"]

