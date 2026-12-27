"""Exercise Pillar-4 exposure decisions and their actual ledger consumers."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from fractalpus.autophagy import score_organ_roi_from_ledger
from fractalpus.autophagy.entropy_reaper_bot import run_entropy_reaper_bot
from fractalpus.bridges import (
    WorkflowGenConfig,
    generate_gh_actions_workflow,
    validate_workflow_yaml,
    write_gh_actions_workflow,
)
from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
    DEFAULT_MIN_FAIR_EVAL_INVOCATIONS,
    STATUS_UNREALIZED_POTENTIAL,
    evaluate_decision_effect_gates,
)
from fractalpus.octopus_ledger.emitter import emit_organ_event, read_ledger_events
from fractalpus.stack_profiler import (
    StackDetection,
    profile_repo,
    register_stack_adapter,
    unregister_stack_adapter,
)


def events(ops: Path, producer: str) -> list[dict]:
    ledger = ops / "capability_ledger.jsonl"
    if not ledger.exists():
        return []
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    receipts = [row for row in rows if row["capability_id"] == producer]
    for row in receipts:
        assert row["stage"] == row["state"] == row["event_type"]
        if row["stage"] == "effective":
            assert row["provenance"] == "live_execution"
            detail = row["detail"]
            assert detail["outcome_label"] == "SOUND"
            assert detail["evidence"] == detail["decision_effect"]["behavioral_delta"]
    return receipts


def verified_delta(rows: list[dict]) -> dict:
    invoked, effective = rows
    assert (invoked["state"], effective["state"]) == ("invoked", "effective")
    assert invoked["event_id"] != effective["event_id"]
    assert invoked["execution_id"] == effective["execution_id"]
    assert invoked["execution_id"]
    assert not invoked["detail"]["operational_credit"]
    detail = effective["detail"]
    assert detail["decision_contract"]["schema_version"] == DECISION_CONTRACT_SCHEMA
    assert detail["decision_effect"]["schema_version"] == DECISION_EFFECT_SCHEMA
    verdict = evaluate_decision_effect_gates(effective)
    assert verdict["effective_state"] == "EFFECTIVE", verdict["gate_failures"]
    assert verdict["operational_credit"] == detail["operational_credit"]
    delta = detail["decision_effect"]["behavioral_delta"]
    assert delta["before"] != delta["after"]
    return delta


def test_orphan_benefit_cannot_retire_or_promote_unexposed_shim(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    shim = tmp_path / "legacy_shim.py"
    source = "def plugin(): return True\n"
    shim.write_text(source, encoding="utf-8")
    for state in ("available", "enabled", "effective"):
        emit_organ_event(
            shim.stem,
            state,
            ops_dir=ops,
            detail={
                "wave_id": "wave-orphan",
                "measured_benefit": {"blocked": True},
                "comparative_evaluation": {"evaluated": True, "redundant": True},
            },
        )

    report = score_organ_roi_from_ledger(tmp_path)
    score = report["organ_scores"][shim.stem]
    assert score["classification"] == STATUS_UNREALIZED_POTENTIAL
    assert not score["compost_candidate"]
    assert shim.stem in report["unrealized_potential_organs"]
    assert shim.stem not in report["keep_organs"]
    assert not report["compost_recommendations"]
    assert "autophagy" not in report["organ_scores"]
    actions = verified_delta(events(ops, "autophagy"))["after"]
    assert actions[shim.stem] == score["recommended_action"] == "diagnose_and_integrate"

    plan = run_entropy_reaper_bot(tmp_path, dry_run=False, enable_jev=False)
    finding = next(item for item in plan.findings if item.path == shim.name)
    assert finding.metadata["classification"] == STATUS_UNREALIZED_POTENTIAL
    assert not finding.safe_auto_pr
    assert not finding.diff_preview
    assert shim.read_text(encoding="utf-8") == source
    dispositions = verified_delta(events(ops, "fractalpus.autophagy.entropy_reaper_bot"))["after"]
    assert dispositions[finding.finding_id] is False


def test_comparative_review_requires_exposure_and_stays_advisory(tmp_path: Path) -> None:
    ops = tmp_path / "alternate-ops"
    ops.mkdir()
    shim = tmp_path / "compat.py"
    shim.write_text("legacy = True\n", encoding="utf-8")
    for index in range(DEFAULT_MIN_FAIR_EVAL_INVOCATIONS):
        emit_organ_event(
            shim.stem,
            "invoked",
            ops_dir=ops,
            detail={
                "wave_id": f"wave-{index}",
                "comparative_evaluation": {"evaluated": True, "harmful": True},
            },
        )
    plan = run_entropy_reaper_bot(tmp_path, ops_dir=ops, enable_jev=False)
    finding = next(item for item in plan.findings if item.path == shim.name)
    assert finding.metadata["recommended_action"] == "comparative_retirement_review"
    assert not finding.safe_auto_pr
    assert shim.is_file()
    receipt, = events(ops, "fractalpus.autophagy.entropy_reaper_bot")
    assert receipt["state"] == "invoked"
    assert receipt["provenance"] == "dry_run"
    assert not (tmp_path / ".ops").exists()


def test_empty_scoring_does_not_feed_itself(tmp_path: Path) -> None:
    assert not score_organ_roi_from_ledger(tmp_path)["effective"]
    assert not score_organ_roi_from_ledger(tmp_path)["effective"]
    rows = events(tmp_path / ".ops", "autophagy")
    assert {row["state"] for row in rows} == {"invoked"}


def test_session_dispatch_consumes_registered_adapter_and_commands(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    marker = tmp_path / "widget.project"
    marker.touch()
    command = "widget verify"

    @register_stack_adapter("widget")
    def detect_widget(snapshot):
        if snapshot.has_file(marker.name):
            return StackDetection("widget", "Widget", 1.0, verify_commands=[command])
        return None

    try:
        report = profile_repo(tmp_path)
    finally:
        unregister_stack_adapter("widget")

    overlay = report.to_init_overlay()["stack_profile"]
    assert overlay["commands"]["verify"] == [command]
    registry = events(ops, "fractalpus.stack_profiler.adapters")
    assert registry[0]["phase"] == "session_start"
    assert registry[0]["detail"]["event"] == "stack_adapter_registry_discovered"
    assert verified_delta(registry)["after"] == overlay["detected_stacks"] == ["widget"]
    selected = verified_delta(events(ops, "fractalpus.stack_profiler.detector"))["after"]
    assert selected["verify"] == overlay["commands"]["verify"]
    scores = score_organ_roi_from_ledger(tmp_path, emit_ledger=False)
    assert "fractalpus.stack_profiler.adapters" in scores["keep_organs"]


def test_empty_session_and_read_only_preview_do_not_claim_effects(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    profile_repo(tmp_path)
    assert not ops.exists()
    ops.mkdir()
    assert not profile_repo(tmp_path).stacks
    rows = read_ledger_events(ops)
    assert {row["state"] for row in rows} == {"invoked"}
    (tmp_path / "pyproject.toml").touch()
    assert profile_repo(tmp_path, emit_ledger=False).stacks
    assert read_ledger_events(ops) == rows


def test_bridge_credits_only_verified_content_changes(tmp_path: Path) -> None:
    producer = "fractalpus.bridges.gh_actions_bridge"
    ops = tmp_path / ".ops"
    with pytest.raises(ValueError):
        write_gh_actions_workflow(tmp_path, out_path="../escape.yml")
    assert not events(ops, producer)

    receipt = write_gh_actions_workflow(tmp_path)
    target = Path(receipt["path"])
    assert validate_workflow_yaml(target.read_text(encoding="utf-8"))["valid"]
    initial = verified_delta(events(ops, producer))
    assert initial["before"] is None
    assert initial["after"] == hashlib.sha256(target.read_bytes()).hexdigest()

    assert not write_gh_actions_workflow(tmp_path)["changed"]
    unchanged = events(ops, producer)
    assert unchanged[-1]["state"] == "invoked"
    assert not unchanged[-1]["detail"]["operational_credit"]

    config = WorkflowGenConfig(fail_on_warn=True)
    assert write_gh_actions_workflow(tmp_path, config=config)["changed"]
    assert target.read_bytes() == generate_gh_actions_workflow(config).encode("utf-8")
    changed = verified_delta(events(ops, producer)[len(unchanged):])
    assert changed["before"] == initial["after"]
    assert changed["after"] == hashlib.sha256(target.read_bytes()).hexdigest()
