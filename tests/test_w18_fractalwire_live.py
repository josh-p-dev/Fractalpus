"""Unit and integration tests for Wave 18D FractalWire live evaluation.

Covers:
Part 1: ``fractalpus.wire_fleet_bridge``
  - ShadowBridgeConfig defaults (Gen-2 shorthand disabled, fail-open enabled)
  - Event-eliminable observation (EVENT_ELIMINATED, 0 wire tokens, triggers fired)
  - Non-eliminable observation (FWP3, roundtrip_ok, flattened English, spooky alerts)
  - replay_traces record & summary accounting, roundtrip_fidelity, reduction %, tokenizer
  - Fail-open (FALLBACK_ERROR) and fail-closed (raises) on malformed inputs
  - JSONL telemetry persistence under tmp_path
  - default_fractalpus_standing_rules() and default_fleet_bridge()

Part 2: ``benchmarks.wire_protocol_bench`` Live 3-Arm Harness
  - build_live_multihop_tasks determinism, schema, tier scaling (1..4), invalid tier
  - _reduce_trace_ground_truth edge cases (stale receipt, rev override, premature closure,
    transitive depends_on chain, auto_merge_green trigger followed by regression)
  - grade_live_answer exact JSON, markdown fence, case-insensitive SHA, wrong int,
    bool-as-int rejection, wrong entity list, invalid JSON
  - mcnemar_exact_test boundary, known exact value, symmetry
  - export_pilot_packets & grade_pilot_answers (zero leakage, target band)
  - export_blinded_benchmark & grade_blinded_benchmark (54 trials, 6 batches, shuffled labels,
    zero leakage, balanced mapping, fail-closed missing answer, full unblinding, Wilson CI,
    z-test, exact McNemar, receipt_sha256 integrity, zero machine-local paths, C3 overhead)
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any

import pytest

from benchmarks import wire_protocol_bench as wpb
from fractalpus.wire_fleet_bridge import (
    Gen34ShadowFleetBridge,
    ShadowBridgeConfig,
    ShadowTelemetrySummary,
    ShadowTraceRecord,
    default_fleet_bridge,
    default_fractalpus_standing_rules,
)

EXPECTED_ANSWER_KEYS = {
    "final_target_sha",
    "open_astra_p0_p1_total",
    "stale_receipt_entities",
    "blocked_entities",
    "ready_to_merge_entities",
    "auto_merge_triggers_fired",
}


# ---------------------------------------------------------------------------
# Part 1: fractalpus/wire_fleet_bridge.py
# ---------------------------------------------------------------------------


def test_shadow_bridge_config_defaults() -> None:
    cfg = ShadowBridgeConfig()
    assert cfg.enable_gen2_shorthand is False
    assert cfg.fail_open is True
    assert cfg.telemetry_path is None
    assert cfg.tokenizer_model == "cl100k_base"


def test_default_standing_rules_and_fleet_bridge() -> None:
    rules = default_fractalpus_standing_rules()
    assert len(rules) >= 1
    rule_ids = {r.rule_id for r in rules}
    assert "issue_in_review" in rule_ids
    assert "issue_ci_green" in rule_ids
    assert "pr_merged" in rule_ids

    bridge = default_fleet_bridge()
    assert isinstance(bridge, Gen34ShadowFleetBridge)
    assert bridge.config.enable_gen2_shorthand is False
    assert bridge.config.fail_open is True


def test_shadow_observe_event_eliminable_message() -> None:
    bridge = default_fleet_bridge()
    rec = bridge.shadow_observe(
        "STATUS_UPDATE",
        "issue:501",
        {"status": "in_review"},
        prose_text=(
            "Issue 501 has moved into in_review status and is ready for reviewer "
            "notification and board synchronization."
        ),
        expected_action="notify_reviewer_and_sync_board",
        event_eliminable=True,
        write_telemetry=False,
    )
    assert isinstance(rec, ShadowTraceRecord)
    assert rec.register_used == "EVENT_ELIMINATED"
    assert rec.zero_token_eliminated is True
    assert rec.wire_tokens == 0
    assert len(rec.triggers_fired) >= 1
    assert any(
        t["action_trigger"] == "notify_reviewer_and_sync_board"
        for t in rec.triggers_fired
    )
    assert rec.gen2_enabled is False
    assert rec.roundtrip_ok is True
    assert rec.error is None
    assert rec.prose_tokens > 0
    assert rec.tokenizer != ""


def test_shadow_observe_non_eliminable_fwp3_message() -> None:
    bridge = default_fleet_bridge()
    rec = bridge.shadow_observe(
        "PROGRESS",
        "lane:test_lane_1",
        {"progress_pct": 50, "status": "completed", "tests_failed": 2},
        prose_text=(
            "Lane test_lane_1 progress update: 50 percent complete, status marked "
            "completed while two tests are still failing."
        ),
        event_eliminable=False,
        write_telemetry=False,
    )
    assert rec.register_used == "FWP3"
    assert rec.zero_token_eliminated is False
    assert rec.wire_tokens > 0
    assert rec.roundtrip_ok is True
    assert isinstance(rec.flattened_english, str)
    assert rec.flattened_english.strip() != ""
    assert isinstance(rec.spooky_alerts, (tuple, list))
    assert rec.spooky_alert_count == len(rec.spooky_alerts)
    assert rec.gen2_enabled is False
    assert rec.error is None


def test_shadow_observe_normal_non_eliminable_fwp3_message() -> None:
    bridge = default_fleet_bridge()
    rec = bridge.shadow_observe(
        "NOTE",
        "issue:502",
        {"note": "Calibration pending reviewer sign-off"},
        prose_text="Note for issue 502: calibration pending reviewer sign-off.",
        event_eliminable=False,
        write_telemetry=False,
    )
    assert rec.register_used == "FWP3"
    assert rec.roundtrip_ok is True
    assert rec.flattened_english.strip() != ""
    assert isinstance(rec.spooky_alerts, (tuple, list))
    assert rec.spooky_alert_count == len(rec.spooky_alerts)
    assert rec.gen2_enabled is False


def test_replay_traces_summary_accounting() -> None:
    bridge = default_fleet_bridge()
    traces = [
        {
            "msg_type": "STATUS_UPDATE",
            "entity_id": "issue:600",
            "state_delta": {"status": "in_review"},
            "prose_text": "Issue 600 moved to in_review for reviewer notification.",
            "expected_action": "notify_reviewer_and_sync_board",
            "event_eliminable": True,
        },
        {
            "msg_type": "CI_STATUS",
            "entity_id": "issue:600",
            "state_delta": {"ci_status": "green"},
            "prose_text": "CI checks for issue 600 are green and ready for stream merge.",
            "expected_action": "eligible_for_stream_merge",
            "event_eliminable": True,
        },
        {
            "msg_type": "NOTE",
            "entity_id": "lane:alpha",
            "state_delta": {"note": "Investigating flaky retry timing"},
            "prose_text": "Lane alpha is investigating flaky retry timing in local tests.",
            "event_eliminable": False,
        },
    ]
    records, summary = bridge.replay_traces(traces, write_telemetry=False)
    assert len(records) == 3
    assert isinstance(summary, ShadowTelemetrySummary)
    assert summary.total_messages == 3
    assert summary.zero_token_eliminated_count == 2
    assert summary.fwp3_encoded_count == 1
    assert summary.fallback_error_count == 0
    assert summary.gen2_enabled is False
    assert summary.total_prose_tokens == sum(r.prose_tokens for r in records)
    assert summary.total_compact_json_tokens == sum(r.compact_json_tokens for r in records)
    assert summary.total_wire_tokens == sum(r.wire_tokens for r in records)
    assert summary.roundtrip_fidelity == 1.0
    expected_reduction = round(
        (1.0 - summary.total_wire_tokens / summary.total_prose_tokens) * 100.0, 2
    )
    assert summary.wire_reduction_pct_vs_prose == expected_reduction
    assert summary.tokenizer != ""


def test_fail_open_and_fail_closed_on_malformed_inputs() -> None:
    open_bridge = default_fleet_bridge()
    err_empty_msg = open_bridge.shadow_observe(
        "",
        "issue:700",
        {"status": "in_review"},
        prose_text="Invalid empty msg_type test.",
        write_telemetry=False,
    )
    assert err_empty_msg.register_used == "FALLBACK_ERROR"
    assert err_empty_msg.error is not None and len(err_empty_msg.error) > 0
    assert err_empty_msg.roundtrip_ok is False
    assert err_empty_msg.zero_token_eliminated is False

    err_bad_delta = open_bridge.shadow_observe(
        "STATUS_UPDATE",
        "issue:701",
        "not-a-dict",  # type: ignore[arg-type]
        prose_text="Invalid non-dict state_delta test.",
        write_telemetry=False,
    )
    assert err_bad_delta.register_used == "FALLBACK_ERROR"
    assert err_bad_delta.error is not None and "dict" in err_bad_delta.error.lower()

    summary = open_bridge.summarize()
    assert summary.total_messages == 2
    assert summary.fallback_error_count == 2

    closed_bridge = Gen34ShadowFleetBridge(
        config=ShadowBridgeConfig(fail_open=False, enable_gen2_shorthand=False)
    )
    with pytest.raises(ValueError, match="msg_type"):
        closed_bridge.shadow_observe(
            "",
            "issue:702",
            {"status": "in_review"},
            write_telemetry=False,
        )
    with pytest.raises(TypeError, match="state_delta"):
        closed_bridge.shadow_observe(
            "STATUS_UPDATE",
            "issue:703",
            ["not", "a", "dict"],  # type: ignore[arg-type]
            write_telemetry=False,
        )


def test_telemetry_jsonl_written_and_matches_records(tmp_path: Path) -> None:
    telemetry_file = tmp_path / "shadow" / "wire_telemetry.jsonl"
    bridge = default_fleet_bridge(telemetry_path=telemetry_file)

    r1 = bridge.shadow_observe(
        "PR_EVENT",
        "pr:801",
        {"status": "merged"},
        prose_text="Pull request 801 merged into main.",
        event_eliminable=True,
        write_telemetry=True,
    )
    r2 = bridge.shadow_observe(
        "NOTE",
        "issue:802",
        {"note": "Documenting rollout status"},
        prose_text="Issue 802 note documenting rollout status.",
        event_eliminable=False,
        write_telemetry=True,
    )

    assert telemetry_file.exists()
    lines = [line for line in telemetry_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 2

    parsed = [json.loads(line) for line in lines]
    assert parsed[0] == r1.to_dict()
    assert parsed[1] == r2.to_dict()
    assert parsed[0]["register_used"] == "EVENT_ELIMINATED"
    assert parsed[1]["register_used"] == "FWP3"


# ---------------------------------------------------------------------------
# Part 2: benchmarks/wire_protocol_bench.py Live 3-Arm Harness
# ---------------------------------------------------------------------------


def _find_machine_local_paths(text: str) -> list[str]:
    """Detect Windows drive paths or POSIX user home paths without embedding literals."""
    patterns = [
        r"[A-Za-z]:\\",
        r"[A-Za-z]:/Users/",
        r"/Users/[A-Za-z0-9._-]+",
        r"/home/[A-Za-z0-9._-]+",
    ]
    hits: list[str] = []
    for pat in patterns:
        hits.extend(re.findall(pat, text))
    return hits


def _build_answers_from_ground_truth(
    ground_truth: dict[str, Any],
    *,
    pass_indices: set[int] | None = None,
) -> dict[str, str]:
    """Create a mapping of packet/task ID -> JSON answer string from private ground truth."""
    answers: dict[str, str] = {}
    items = (
        list(ground_truth.items())
        if isinstance(ground_truth, dict)
        else []
    )
    for idx, (key, expected) in enumerate(items):
        if pass_indices is not None and idx not in pass_indices:
            wrong = dict(expected)
            wrong["open_astra_p0_p1_total"] = int(wrong["open_astra_p0_p1_total"]) + 99
            answers[key] = json.dumps(wrong)
        else:
            answers[key] = json.dumps(expected)
    return answers


def test_build_live_multihop_tasks_determinism_schema_and_tier_scaling() -> None:
    tasks_a = wpb.build_live_multihop_tasks(count=6, difficulty_tier=2, seed=20261220)
    tasks_b = wpb.build_live_multihop_tasks(count=6, difficulty_tier=2, seed=20261220)
    assert tasks_a == tasks_b
    assert len(tasks_a) == 6

    required_task_keys = {
        "task_id",
        "difficulty_tier",
        "target_entity",
        "initial_entities",
        "events",
        "expected_answer",
    }
    for task in tasks_a:
        assert required_task_keys.issubset(task.keys())
        assert task["difficulty_tier"] == 2
        assert set(task["expected_answer"].keys()) == EXPECTED_ANSWER_KEYS

    expected_scaling = {1: (3, 5), 2: (4, 7), 3: (5, 9), 4: (6, 11), 5: (8, 15)}
    prev_entities, prev_events = 0, 0
    for tier, (exp_entities, exp_events) in expected_scaling.items():
        tier_tasks = wpb.build_live_multihop_tasks(count=2, difficulty_tier=tier, seed=42)
        assert len(tier_tasks) == 2
        for t in tier_tasks:
            ent_count = len(t["initial_entities"])
            evt_count = len(t["events"])
            assert ent_count == exp_entities
            assert evt_count == exp_events
        assert exp_entities > prev_entities
        assert exp_events > prev_events
        prev_entities, prev_events = exp_entities, exp_events

    with pytest.raises(ValueError):
        wpb.build_live_multihop_tasks(count=1, difficulty_tier=0, seed=1)
    with pytest.raises(ValueError):
        wpb.build_live_multihop_tasks(count=1, difficulty_tier=6, seed=1)


def test_reduce_trace_ground_truth_edge_cases() -> None:
    task_spec: dict[str, Any] = {
        "task_id": "EDGE_001",
        "difficulty_tier": 2,
        "target_entity": "E1",
        "initial_entities": [
            {
                "entity_id": "E1",
                "delta_rev": 2,
                "sha": "aaa1111",
                "status": "in_progress",
                "ci": "PENDING",
                "astra_p0_p1": 0,
                "strict_done": False,
                "depends_on": ["E2"],
                "tests_failed": 0,
                "active": True,
            },
            {
                "entity_id": "E2",
                "delta_rev": 1,
                "sha": "bbb2222",
                "status": "in_progress",
                "ci": "PENDING",
                "astra_p0_p1": 0,
                "strict_done": False,
                "depends_on": ["E3"],
                "tests_failed": 0,
                "active": True,
            },
            {
                "entity_id": "E3",
                "delta_rev": 1,
                "sha": "ccc3333",
                "status": "in_progress",
                "ci": "RED",
                "astra_p0_p1": 1,
                "strict_done": False,
                "depends_on": [],
                "tests_failed": 1,
                "active": True,
            },
        ],
        "events": [
            # Stale receipt for E1 (ref_rev 1 < current delta_rev 2): flagged and ignored.
            {
                "event_seq": 1,
                "entity_id": "E1",
                "msg_type": "STATUS_UPDATE",
                "ref_rev": 1,
                "ref_sha": "aaa1111",
                "updates": {"sha": "deadbee", "status": "completed"},
                "description": "stale receipt",
            },
            # Premature-closure trap on E3 (status completed while tests_failed > 0 / ci RED).
            {
                "event_seq": 2,
                "entity_id": "E3",
                "msg_type": "DONE",
                "ref_rev": 1,
                "ref_sha": "ccc3333",
                "updates": {"status": "completed", "ci": "RED", "tests_failed": 1, "strict_done": False},
                "description": "premature closure trap",
            },
            # Valid rev override updating E1 head SHA.
            {
                "event_seq": 3,
                "entity_id": "E1",
                "msg_type": "REVIEW",
                "ref_rev": 2,
                "ref_sha": "aaa1111",
                "updates": {
                    "sha": "1234abc",
                    "status": "in_review",
                    "ci": "GREEN",
                    "astra_p0_p1": 0,
                    "strict_done": True,
                    "tests_failed": 0,
                },
                "description": "valid override on E1",
            },
            # Unblock E3 and E2 transiently? No — keep E3 blocked so transitive chain blocks E1.
            # Later regression on E1.
            {
                "event_seq": 4,
                "entity_id": "E1",
                "msg_type": "ALERT",
                "ref_rev": 3,
                "ref_sha": "1234abc",
                "updates": {
                    "ci": "RED",
                    "astra_p0_p1": 1,
                    "strict_done": False,
                    "tests_failed": 2,
                },
                "description": "regression on E1",
            },
        ],
    }

    reduced = wpb._reduce_trace_ground_truth(task_spec)
    assert set(reduced.keys()) == EXPECTED_ANSWER_KEYS
    # Stale receipt must NOT have overwritten E1 head SHA; rev override did.
    assert reduced["final_target_sha"] == "1234abc"
    assert reduced["stale_receipt_entities"] == ["E1"]
    # Transitive blocker chain: E3 blocks E2, which blocks E1.
    assert reduced["blocked_entities"] == ["E1", "E2", "E3"]
    # E3 has open_astra_p0_p1=1 and E1 regressed to 1 -> total 2.
    assert reduced["open_astra_p0_p1_total"] == 2
    assert reduced["auto_merge_triggers_fired"] == 0
    assert reduced["ready_to_merge_entities"] == []


def test_grade_live_answer_variants() -> None:
    expected = {
        "final_target_sha": "9f3a1c2",
        "open_astra_p0_p1_total": 1,
        "stale_receipt_entities": ["E2"],
        "blocked_entities": ["E1", "E3"],
        "ready_to_merge_entities": [],
        "auto_merge_triggers_fired": 0,
    }

    ok, _parsed, err = wpb.grade_live_answer(json.dumps(expected), expected)
    assert ok is True
    assert err is None

    fenced = f"Here is the answer:\n```json\n{json.dumps(expected)}\n```"
    ok, _parsed, err = wpb.grade_live_answer(fenced, expected)
    assert ok is True
    assert err is None

    upper_sha = dict(expected, final_target_sha="9F3A1C2")
    ok, _parsed, err = wpb.grade_live_answer(json.dumps(upper_sha), expected)
    assert ok is True
    assert err is None

    wrong_int = dict(expected, open_astra_p0_p1_total=2)
    ok, _parsed, err = wpb.grade_live_answer(json.dumps(wrong_int), expected)
    assert ok is False

    bool_as_int = dict(expected, open_astra_p0_p1_total=True, auto_merge_triggers_fired=False)
    ok, _parsed, err = wpb.grade_live_answer(json.dumps(bool_as_int), expected)
    assert ok is False

    wrong_list = dict(expected, blocked_entities=["E1"])
    ok, _parsed, err = wpb.grade_live_answer(json.dumps(wrong_list), expected)
    assert ok is False

    ok, _parsed, err = wpb.grade_live_answer("not valid json {{{", expected)
    assert ok is False
    assert isinstance(err, str) and err.strip() != ""


def test_mcnemar_exact_test_properties() -> None:
    assert wpb.mcnemar_exact_test(0, 0) == 1.0
    assert math.isclose(wpb.mcnemar_exact_test(6, 0), 0.03125, rel_tol=1e-9)
    assert wpb.mcnemar_exact_test(7, 2) == wpb.mcnemar_exact_test(2, 7)
    assert wpb.mcnemar_exact_test(0, 6) == wpb.mcnemar_exact_test(6, 0)


def test_export_and_grade_pilot_packets(tmp_path: Path) -> None:
    pilot_dir = tmp_path / "pilot"
    wpb.export_pilot_packets(pilot_dir, count=6, difficulty_tier=2, seed=20261220)

    packets_dir = pilot_dir / "pilot" / "packets"
    gt_path = pilot_dir / "pilot" / "private" / "ground_truth.json"
    assert packets_dir.is_dir()
    assert gt_path.is_file()

    packet_files = sorted(packets_dir.glob("*.json"))
    assert len(packet_files) == 6

    gt_data = json.loads(gt_path.read_text(encoding="utf-8"))
    for pf in packet_files:
        text = pf.read_text(encoding="utf-8")
        assert "expected_answer" not in text
        for expected_ans in gt_data["expected_answers"].values():
            exact_json = json.dumps(expected_ans, sort_keys=True)
            assert exact_json not in text

    # 3/6 pass -> pass_rate == 0.5, in_target_band is True
    half_path = tmp_path / "pilot_half.json"
    half_path.write_text(
        json.dumps(_build_answers_from_ground_truth(gt_data["expected_answers"], pass_indices={0, 1, 2})),
        encoding="utf-8",
    )
    half_res = wpb.grade_pilot_answers(pilot_dir, half_path)
    assert half_res["pass_rate"] == 0.5
    assert half_res["in_target_band"] is True

    # 6/6 pass -> pass_rate == 1.0, in_target_band is False
    all_path = tmp_path / "pilot_all.json"
    all_path.write_text(
        json.dumps(_build_answers_from_ground_truth(gt_data["expected_answers"], pass_indices={0, 1, 2, 3, 4, 5})),
        encoding="utf-8",
    )
    all_res = wpb.grade_pilot_answers(pilot_dir, all_path)
    assert all_res["pass_rate"] == 1.0
    assert all_res["in_target_band"] is False

    # 0/6 pass -> pass_rate == 0.0, in_target_band is False
    none_path = tmp_path / "pilot_none.json"
    none_path.write_text(
        json.dumps(_build_answers_from_ground_truth(gt_data["expected_answers"], pass_indices=set())),
        encoding="utf-8",
    )
    none_res = wpb.grade_pilot_answers(pilot_dir, none_path)
    assert none_res["pass_rate"] == 0.0
    assert none_res["in_target_band"] is False


def test_export_and_grade_blinded_benchmark(tmp_path: Path) -> None:
    bench_dir = tmp_path / "bench"
    wpb.export_blinded_benchmark(
        bench_dir,
        count=18,
        difficulty_tier=2,
        seed=20261220,
        batch_size=9,
    )

    blinded_dir = bench_dir / "blinded"
    packets_dir = blinded_dir / "packets"
    batches_dir = blinded_dir / "batches"
    mapping_path = bench_dir / "private" / "arm_mapping.json"

    assert packets_dir.is_dir()
    assert batches_dir.is_dir()
    assert mapping_path.is_file()

    packet_files = sorted(packets_dir.glob("*.json"))
    batch_files = sorted(batches_dir.glob("*.json"))
    assert len(packet_files) == 54
    assert len(batch_files) == 6

    # Zero leakage inside blinded/
    for file_path in blinded_dir.rglob("*"):
        if file_path.is_file():
            content = file_path.read_text(encoding="utf-8")
            assert '"B0"' not in content
            assert '"B1"' not in content
            assert '"C3"' not in content
            assert "expected_answer" not in content

    mapping = json.loads(mapping_path.read_text(encoding="utf-8"))
    gt_data = json.loads((bench_dir / "private" / "ground_truth.json").read_text(encoding="utf-8"))
    assert len(mapping) == 54

    arm_counts: dict[str, int] = {}
    task_label_orders: dict[str, dict[str, str]] = {}
    for trial_id, entry in mapping.items():
        real_arm = entry["true_arm"]
        blinded_label = entry["arm_label"]
        task_id = entry["task_id"]
        arm_counts[real_arm] = arm_counts.get(real_arm, 0) + 1
        task_label_orders.setdefault(task_id, {})[blinded_label] = real_arm

    assert arm_counts == {"B0": 18, "B1": 18, "C3": 18}
    distinct_orders = {
        tuple(sorted(label_map.items()))
        for label_map in task_label_orders.values()
    }
    assert len(distinct_orders) > 1

    # Build complete answers map from private ground truth.
    all_answers: dict[str, str] = {}
    for trial_id, entry in mapping.items():
        expected = gt_data["expected_answers"][entry["task_id"]]
        all_answers[trial_id] = json.dumps(expected)

    # Missing trial answer must fail closed with ValueError.
    missing_answers = dict(all_answers)
    first_key = next(iter(missing_answers))
    missing_answers.pop(first_key)
    missing_path = tmp_path / "missing_answers.json"
    missing_path.write_text(json.dumps(missing_answers), encoding="utf-8")

    results_json = tmp_path / "results.json"
    summary_md = tmp_path / "summary.md"
    with pytest.raises(ValueError):
        wpb.grade_blinded_benchmark(
            bench_dir,
            missing_path,
            results_json_path=results_json,
            summary_md_path=summary_md,
        )

    # Full valid run unblinds accurately and emits verified receipt.
    full_answers_path = tmp_path / "full_answers.json"
    full_answers_path.write_text(json.dumps(all_answers), encoding="utf-8")
    report = wpb.grade_blinded_benchmark(
        bench_dir,
        full_answers_path,
        results_json_path=results_json,
        summary_md_path=summary_md,
    )

    assert results_json.is_file()
    assert summary_md.is_file()

    raw_report_text = results_json.read_text(encoding="utf-8")
    raw_summary_text = summary_md.read_text(encoding="utf-8")
    report_data = json.loads(raw_report_text)

    assert report_data["live_llm_mode"] is False
    assert report_data["execution_provenance_verified"] is False
    assert report_data["receipt_kind"] == "integrity_only"
    assert report_data["model"] == "unverified_submission"
    assert report_data["tokenizer"] in {"tiktoken:cl100k_base", "calibrated_subword_fallback"}
    assert set(report_data["arms"].keys()) == {"B0", "B1", "C3"}
    assert report_data["arms"]["B0"]["verdict"] == "BASELINE"
    for arm_name in ("B1", "C3"):
        arm_info = report_data["arms"][arm_name]
        assert arm_info["verdict"] in {"MEASURED_BENEFIT", "NEGATIVE", "INCONCLUSIVE"}
        assert "ci_low" in arm_info
        assert "ci_high" in arm_info
        assert "z_stat_vs_b0" in arm_info
        assert "p_value_vs_b0" in arm_info
        assert "mcnemar_p_value_vs_b0" in arm_info
        assert "discordant_pairs" in arm_info

    # Receipt SHA-256 integrity
    recorded_sha = report_data["receipt_sha256"]
    without_sha = {k: v for k, v in report_data.items() if k != "receipt_sha256"}
    canonical = json.dumps(without_sha, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    recomputed_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert recorded_sha == recomputed_sha

    # Zero machine-local paths in generated outputs
    assert _find_machine_local_paths(raw_report_text) == []
    assert _find_machine_local_paths(raw_summary_text) == []

    # C3 token breakdown includes non-zero codebook overhead and event elimination count >= 0
    c3 = report_data["arms"]["C3"]
    assert c3["codebook_prompt_overhead_tokens"] > 0
    assert c3["zero_token_eliminated_events"] >= 0
    assert (
        c3["receiver_input_tokens"] + 18 * c3["codebook_prompt_overhead_tokens"]
        == c3["stateless_packet_receiver_tokens"]
    )
    assert isinstance(report, dict)


def test_b0_prompts_neutral_and_c3_lossless_across_tiers() -> None:
    forbidden_hints = (
        "stale receipt",
        "decoy",
        "premature closure",
        "regression",
        "superseded",
        "mismatched",
    )
    lossless_checked = 0
    for tier in (1, 2, 3, 4, 5):
        tasks = wpb.build_live_multihop_tasks(count=6, difficulty_tier=tier, seed=20261220)
        for task in tasks:
            b0_prompt, _ = wpb._encode_task_b0(task)
            b0_lower = b0_prompt.lower()
            for hint in forbidden_hints:
                assert hint not in b0_lower, f"Leaked hint {hint!r} in B0 prompt for {task['task_id']}"

            target_init = next(
                e for e in task["initial_entities"] if e["entity_id"] == task["target_entity"]
            )
            final_sha = task["expected_answer"]["final_target_sha"]
            if final_sha.lower() != target_init["sha"].lower():
                c3_prompt, _ = wpb._encode_task_c3(task)
                assert final_sha in c3_prompt, (
                    f"C3 prompt dropped final_target_sha {final_sha!r} for {task['task_id']}"
                )
                lossless_checked += 1

    assert lossless_checked > 0


# ---------------------------------------------------------------------------
# Pass-1 Astra Audit P1 Regression Tests (All 7 Findings)
# ---------------------------------------------------------------------------


def test_p1_1_symmetric_token_accounting_includes_full_trace_body() -> None:
    tasks = wpb.build_live_multihop_tasks(count=3, difficulty_tier=5, seed=20261220)
    for task in tasks:
        b0_prompt, b0_payload = wpb._encode_task_b0(task)
        b1_prompt, b1_payload = wpb._encode_task_b1(task)
        c3_prompt, c3_stats = wpb._encode_task_c3(task)

        # All arms must include equivalent INIT/TRACE/rules framing in sender_output_tokens.
        assert b0_payload > 0
        assert b1_payload > 0
        assert c3_stats["sender_output_tokens"] > 0
        # C3 sender_output_tokens must equal the full trace body (prompt minus preamble and suffix).
        preamble_tok = wpb.count_tokens(wpb._compact_c3_live_preamble())
        suffix_tok = wpb.count_tokens(
            wpb._live_question_suffix(task["task_id"], task["target_entity"])
        )
        # Allow minor BPE boundary variance of <= 4 tokens.
        expected_c3_sender = wpb.count_tokens(c3_prompt) - preamble_tok - suffix_tok
        assert abs(c3_stats["sender_output_tokens"] - expected_c3_sender) <= 4
        # Receiver input tokens excludes the once-per-session preamble.
        assert c3_stats["receiver_input_tokens"] <= c3_stats["stateless_packet_receiver_tokens"]
        assert c3_stats["sender_output_tokens"] < b0_payload


def test_p1_2_c3_prompt_no_ground_truth_leakage() -> None:
    tasks = wpb.build_live_multihop_tasks(count=6, difficulty_tier=5, seed=20261220)
    for task in tasks:
        c3_prompt, c3_stats = wpb._encode_task_c3(task)
        trace_section = c3_prompt.split("TRACE:", 1)[1]
        assert "STALE_ALERT" not in trace_section
        assert "[REJECTED_STALE]" not in trace_section
        assert "[BUS:auto_merge_green" not in trace_section
        assert c3_stats["zero_token_eliminated_events"] == 0


def test_p1_3_unverified_submission_does_not_claim_live_provenance(tmp_path: Path) -> None:
    bench_dir = tmp_path / "bench"
    wpb.export_blinded_benchmark(bench_dir, count=3, difficulty_tier=5, seed=20261220)
    mapping = json.loads((bench_dir / "private" / "arm_mapping.json").read_text(encoding="utf-8"))
    gt_data = json.loads((bench_dir / "private" / "ground_truth.json").read_text(encoding="utf-8"))
    answers = {
        tid: json.dumps(gt_data["expected_answers"][meta["task_id"]])
        for tid, meta in mapping.items()
    }
    ans_path = tmp_path / "answers.json"
    ans_path.write_text(json.dumps(answers), encoding="utf-8")

    # Without execution_provenance -> integrity_only / unverified_submission.
    report_unverified = wpb.grade_blinded_benchmark(
        bench_dir,
        ans_path,
        results_json_path=tmp_path / "r1.json",
        summary_md_path=tmp_path / "s1.md",
    )
    assert report_unverified["live_llm_mode"] is False
    assert report_unverified["execution_provenance_verified"] is False
    assert report_unverified["receipt_kind"] == "integrity_only"
    assert report_unverified["model"] == "unverified_submission"

    # With verified execution_provenance -> provenance_bound.
    report_verified = wpb.grade_blinded_benchmark(
        bench_dir,
        ans_path,
        results_json_path=tmp_path / "r2.json",
        summary_md_path=tmp_path / "s2.md",
        execution_provenance={"verified": True, "worker_receipts": ["worker-abc-123"]},
    )
    assert report_verified["live_llm_mode"] is True
    assert report_verified["execution_provenance_verified"] is True
    assert report_verified["receipt_kind"] == "provenance_bound"
    assert report_verified["model"] == "gemini-helium-medium"


def test_p1_4_calibration_and_eval_task_sets_disjoint(tmp_path: Path) -> None:
    pilot_dir = tmp_path / "pilot_out"
    bench_dir = tmp_path / "bench_out"
    wpb.export_pilot_packets(pilot_dir, count=6, difficulty_tier=5, seed=20261220)
    wpb.export_blinded_benchmark(bench_dir, count=18, difficulty_tier=5, seed=20261220)

    pilot_gt = json.loads(
        (pilot_dir / "pilot" / "private" / "ground_truth.json").read_text(encoding="utf-8")
    )
    eval_gt = json.loads(
        (bench_dir / "private" / "ground_truth.json").read_text(encoding="utf-8")
    )
    # Must pass cleanly with zero overlap.
    wpb.assert_disjoint_task_sets(pilot_gt["task_specs"], eval_gt["task_specs"])

    # Overlapping task sets must raise ValueError.
    with pytest.raises(ValueError, match="overlap"):
        wpb.assert_disjoint_task_sets(pilot_gt["task_specs"], pilot_gt["task_specs"][:1])


def test_p1_5_duplicate_and_extra_trial_ids_rejected(tmp_path: Path) -> None:
    bench_dir = tmp_path / "bench"
    wpb.export_blinded_benchmark(bench_dir, count=3, difficulty_tier=5, seed=20261220)
    mapping = json.loads((bench_dir / "private" / "arm_mapping.json").read_text(encoding="utf-8"))
    gt_data = json.loads((bench_dir / "private" / "ground_truth.json").read_text(encoding="utf-8"))

    # Duplicate trial_id in list submission must raise ValueError.
    dup_list = [
        {"trial_id": tid, "answer": json.dumps(gt_data["expected_answers"][meta["task_id"]])}
        for tid, meta in mapping.items()
    ]
    dup_list.append(dict(dup_list[0]))
    dup_path = tmp_path / "dup.json"
    dup_path.write_text(json.dumps(dup_list), encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate"):
        wpb.grade_blinded_benchmark(
            bench_dir,
            dup_path,
            results_json_path=tmp_path / "r_dup.json",
            summary_md_path=tmp_path / "s_dup.md",
        )

    # Extra unknown trial_id in dict submission must raise ValueError.
    extra_dict = {
        tid: json.dumps(gt_data["expected_answers"][meta["task_id"]])
        for tid, meta in mapping.items()
    }
    extra_dict["BOGUS-TRIAL-999"] = "{}"
    extra_path = tmp_path / "extra.json"
    extra_path.write_text(json.dumps(extra_dict), encoding="utf-8")
    with pytest.raises(ValueError, match="extra"):
        wpb.grade_blinded_benchmark(
            bench_dir,
            extra_path,
            results_json_path=tmp_path / "r_extra.json",
            summary_md_path=tmp_path / "s_extra.md",
        )


def test_p1_6_bridge_fail_open_survives_persistent_tokenizer_oserror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fractalpus.wire_fleet_bridge as wfb

    def _boom(*args: Any, **kwargs: Any) -> int:
        raise OSError("simulated persistent tokenizer failure")

    monkeypatch.setattr(wfb, "count_tokens", _boom)
    bridge = wfb.default_fleet_bridge()
    rec = bridge.shadow_observe(
        "INVALID|TYPE",
        "issue:999",
        {"status": "open"},
        prose_text="some prose that would fail tokenization",
        write_telemetry=False,
    )
    assert rec.register_used == "FALLBACK_ERROR"
    assert rec.roundtrip_ok is False
    assert rec.prose_tokens == 0
    assert rec.wire_tokens == 0

    records, _summary = bridge.replay_traces(
        [{"msg_type": "ALSO|INVALID", "entity_id": "issue:998", "state_delta": {"status": "open"}}],
        write_telemetry=False,
    )
    assert len(records) == 1
    assert records[0].register_used == "FALLBACK_ERROR"


def test_p1_7_rejected_observation_does_not_contaminate_graph_state() -> None:
    import fractalpus.wire_fleet_bridge as wfb

    bridge = wfb.default_fleet_bridge()
    # Invalid msg_type carrying status=in_review must fail BEFORE mutating self.graph.
    bad_rec = bridge.shadow_observe(
        "BAD|TYPE",
        "issue:777",
        {"status": "in_review"},
        write_telemetry=False,
    )
    assert bad_rec.register_used == "FALLBACK_ERROR"
    assert bad_rec.roundtrip_ok is False
    from fractalpus.wire_protocol import WireProtocolError

    with pytest.raises(WireProtocolError):
        bridge.graph.get("issue:777")

    # A subsequent unrelated NOTE on the same entity must NOT be EVENT_ELIMINATED.
    note_rec = bridge.shadow_observe(
        "NOTE",
        "issue:777",
        {"note": "unrelated commentary"},
        write_telemetry=False,
    )
    assert note_rec.register_used == "FWP3"
    assert note_rec.zero_token_eliminated is False
    assert note_rec.wire_tokens > 0
