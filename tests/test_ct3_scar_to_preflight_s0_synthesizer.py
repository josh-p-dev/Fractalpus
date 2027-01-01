"""Adversarial falsification tests for CT-3 Scar-to-Preflight S0 Rule Synthesizer."""

from __future__ import annotations

from pathlib import Path

from fractalpus.epistemic.scar_to_gate_synthesizer import (
    PREFLIGHT_MIN_CLUSTER_HITS,
    evaluate_preflight_s0_rule_table,
    synthesize_preflight_s0_rule_table,
)
from fractalpus.rsi.scar_compiler import (
    compile_preflight_s0_rule_table,
    evaluate_preflight_s0_command,
)

CLEAN_BASELINE_COMMANDS = (
    "git status -s",
    "git diff --stat",
    "pytest -q tests/unit",
    "ruff check fractalpus/rsi/scar_compiler.py",
    "python -B scripts/anti_theater_guard.py --strict",
    "fractalpus board status",
)

FAILING_COMMAND = "rm -rf .worktrees/feat-stale-lane"


def _make_identical_scars(command: str, count: int) -> list[dict[str, str]]:
    return [
        {
            "scar_id": f"scar-fail-{idx}",
            "text": command,
            "severity": "high",
            "category": "cli_failure",
        }
        for idx in range(count)
    ]


def test_four_identical_scars_synthesize_reason_expiry_s0_rule() -> None:
    scars = _make_identical_scars(FAILING_COMMAND, 4)
    table = synthesize_preflight_s0_rule_table(
        scars,
        clean_corpus=CLEAN_BASELINE_COMMANDS,
        now_utc="2027-01-01T00:00:00Z",
        expiry_days=30,
    )

    assert PREFLIGHT_MIN_CLUSTER_HITS == 3
    assert table["engine"] == "scar_cluster_s0"
    assert len(table["rules"]) == 1
    assert table["rejected_rules"] == []

    rule = table["rules"][0]
    assert rule["hit_count"] == 4
    assert rule["pattern"] == FAILING_COMMAND
    assert rule["reason"]
    assert rule["expiry_utc"] == "2027-01-31T00:00:00Z"
    assert rule["false_positives"] == 0


def test_below_cluster_threshold_does_not_emit_rule() -> None:
    scars = _make_identical_scars(FAILING_COMMAND, 2)
    table = synthesize_preflight_s0_rule_table(
        scars,
        clean_corpus=CLEAN_BASELINE_COMMANDS,
        now_utc="2027-01-01T00:00:00Z",
    )

    assert table["rules"] == []
    assert table["rejected_rules"] == []


def test_clean_corpus_collision_rejects_candidate_rule() -> None:
    scars = _make_identical_scars("git status", 4)
    table = synthesize_preflight_s0_rule_table(
        scars,
        clean_corpus=CLEAN_BASELINE_COMMANDS,
        now_utc="2027-01-01T00:00:00Z",
    )

    assert table["rules"] == []
    assert len(table["rejected_rules"]) == 1
    assert table["rejected_rules"][0]["false_positives"] == 1
    assert table["rejected_rules"][0]["rejection_reason"] == "clean_corpus_false_positive"


def test_synthesized_rule_blocks_failing_invocation_under_5ms_and_passes_clean_corpus(
    tmp_path: Path,
) -> None:
    rule_table_path = tmp_path / "preflight_rules.json"
    scars = _make_identical_scars(FAILING_COMMAND, 4)

    table = compile_preflight_s0_rule_table(
        scars,
        clean_corpus=CLEAN_BASELINE_COMMANDS,
        now_utc="2027-01-01T00:00:00Z",
        output_path=rule_table_path,
    )
    assert rule_table_path.is_file()
    assert len(table["rules"]) == 1

    # Failing invocation MUST be blocked in <5ms.
    blocked_res = evaluate_preflight_s0_command(
        rule_table_path,
        FAILING_COMMAND,
        now_utc="2027-01-02T00:00:00Z",
    )
    assert blocked_res["blocked"] is True
    assert blocked_res["matched_rule_ids"] == [table["rules"][0]["rule_id"]]
    assert blocked_res["reason"]
    assert blocked_res["elapsed_ms"] < 5.0

    # 100% of clean baseline invocations MUST pass in <5ms (false_positives == 0).
    false_positives = 0
    for clean_cmd in CLEAN_BASELINE_COMMANDS:
        res = evaluate_preflight_s0_rule_table(
            table,
            clean_cmd,
            now_utc="2027-01-02T00:00:00Z",
        )
        assert res["elapsed_ms"] < 5.0
        if res["blocked"]:
            false_positives += 1
    assert false_positives == 0


def test_expired_rule_does_not_block() -> None:
    scars = _make_identical_scars(FAILING_COMMAND, 3)
    table = synthesize_preflight_s0_rule_table(
        scars,
        clean_corpus=CLEAN_BASELINE_COMMANDS,
        now_utc="2027-01-01T00:00:00Z",
        expiry_days=7,
    )
    assert len(table["rules"]) == 1

    res = evaluate_preflight_s0_rule_table(
        table,
        FAILING_COMMAND,
        now_utc="2027-01-10T00:00:00Z",
    )
    assert res["blocked"] is False
    assert res["matched_rule_ids"] == []


def test_blood_preflight_rule_table_schema_present() -> None:
    blood_path = (
        Path(__file__).resolve().parents[1]
        / "fractalpus-native"
        / "scar_cluster_s0"
        / "preflight_rules.blood"
    )
    assert blood_path.is_file()
    source = blood_path.read_text(encoding="utf-8")
    assert "pub struct PreflightRule" in source
    assert "pub struct PreflightRuleTable" in source
    assert "pub struct PreflightEvalResult" in source
    assert "pub fn evaluate_command" in source
