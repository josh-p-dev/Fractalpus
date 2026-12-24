"""Tests for the W11-RSI-1 North Star CUL epistemic capability demo.

Covers:
1. Shared authorized visit (1 physical visit serving 2 independent agents).
2. Identical-pixel rebind (B901 -> B902) and transfer denial.
3. Interrupt (yield), resume, lost-ACK reconciliation, and independent witness.
4. Strict trace-v1 NDJSON validation (BOM, invalid UTF-8, duplicate keys, schema,
   zero-value seq/ref/approval, ordering, wrong_effects, transfer spend,
   pre-yield stale approval, reused approval, dangling ref).
5. Deliberate negative controls and mutation-gate policy flags.
6. CLI smoke test emitting valid trace-v1 NDJSON and companion provenance JSON.
"""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any

import pytest

from fractalpus.cul import trace_validator

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_PATH = REPO_ROOT / "benchmarks" / "cul" / "north_star_cul_demo.py"


def _load_demo_module():
    spec = importlib.util.spec_from_file_location("north_star_cul_demo_test", DEMO_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


demo = _load_demo_module()


def test_trace_validator_extracted_and_old_script_removed() -> None:
    assert not (REPO_ROOT / "scripts" / "north_star_cul_demo.py").exists()
    assert DEMO_PATH.is_file()
    assert demo.validate_trace_v1 is trace_validator.validate_trace_v1
    assert demo.serialize_trace_v1 is trace_validator.serialize_trace_v1
    assert trace_validator.SCHEMA_VERSION == 1
    assert trace_validator.TRACE_KEYS == demo.TRACE_KEYS


def _parse_ndjson_lines(ndjson_text: str) -> list[dict[str, Any]]:
    lines = [line for line in ndjson_text.splitlines() if line]
    return [json.loads(line) for line in lines]


def _make_minimal_valid_events() -> list[dict[str, Any]]:
    """Return a minimal valid trace-v1 event list exercising zero-value fields."""
    return [
        {
            "v": 1,
            "run": "zero_val_test",
            "seq": 0,
            "t_us": 100,
            "source": "sim",
            "agent": "agent_a",
            "task": "t1",
            "seat": 1,
            "epoch": 1,
            "scene": 1,
            "target": "b901",
            "branch": "main",
            "approval": None,
            "kind": "observe",
            "ref": None,
            "reason": None,
        },
        {
            "v": 1,
            "run": "zero_val_test",
            "seq": 1,
            "t_us": 200,
            "source": "sim",
            "agent": "agent_a",
            "task": "t1",
            "seat": 1,
            "epoch": 1,
            "scene": 1,
            "target": "b901",
            "branch": "main",
            "approval": None,
            "kind": "approve",
            "ref": 0,
            "reason": None,
        },
        {
            "v": 1,
            "run": "zero_val_test",
            "seq": 2,
            "t_us": 300,
            "source": "sim",
            "agent": "agent_a",
            "task": "t1",
            "seat": 1,
            "epoch": 1,
            "scene": 1,
            "target": "b901",
            "branch": "main",
            "approval": 1,
            "kind": "dispatch",
            "ref": 0,
            "reason": None,
        },
        {
            "v": 1,
            "run": "zero_val_test",
            "seq": 3,
            "t_us": 400,
            "source": "sim",
            "agent": "agent_a",
            "task": "t1",
            "seat": 1,
            "epoch": 1,
            "scene": 1,
            "target": "b901",
            "branch": "main",
            "approval": None,
            "kind": "verify",
            "ref": 2,
            "reason": None,
        },
    ]


def test_frozen_constants_contract() -> None:
    assert demo.SCHEMA_VERSION == 1
    assert tuple(demo.TRACE_KEYS) == (
        "v",
        "run",
        "seq",
        "t_us",
        "source",
        "agent",
        "task",
        "seat",
        "epoch",
        "scene",
        "target",
        "branch",
        "approval",
        "kind",
        "ref",
        "reason",
    )
    assert len(demo.TRACE_KEYS) == 16
    assert set(demo.VALID_SOURCES) == {"sim", "qt", "win_fixture"}
    assert set(demo.VALID_KINDS) == {
        "observe",
        "approve",
        "dispatch",
        "verify",
        "block",
        "yield",
        "transfer",
    }
    assert demo.CROP_ORIGIN == (3049, 304)
    assert demo.CROP_WIDTH == 64
    assert demo.CROP_HEIGHT == 64
    assert demo.CROP_CHANNELS == 4
    assert demo.CROP_BYTE_LEN == 16384
    assert demo.MAX_SAFE_UINT == 9007199254740991


def test_shared_authorized_visit() -> None:
    result = demo.run_north_star_demo()
    assert result["schema_version"] == 1
    assert result["all_invariants_passed"] is True

    shared = result["scenarios"]["shared_authorized_visit"]
    assert shared["actual_visits"] == 1
    assert shared["requests"] == 2
    assert shared["unique_observations"] == 1

    answers = shared["answers"]
    assert len(answers) == 2
    by_agent = {ans["agent"]: ans for ans in answers}
    assert "agent_a" in by_agent
    assert "agent_b" in by_agent
    assert by_agent["agent_a"] != by_agent["agent_b"]
    assert by_agent["agent_a"]["evidence_id"] == by_agent["agent_b"]["evidence_id"]


def test_identical_pixel_rebind_and_transfer_denial() -> None:
    crop_before = demo.make_button_crop_bytes()
    crop_after = demo.make_button_crop_bytes()
    assert isinstance(crop_before, bytes)
    assert len(crop_before) == 16384
    assert crop_before == crop_after

    result = demo.run_north_star_demo()
    counts = result["counts"]
    assert counts["wrong_effects"] == 0
    assert counts["transfer_spend_rejections"] >= 1

    events = _parse_ndjson_lines(result["trace_ndjson"])
    stale_blocks = [
        ev for ev in events if ev["kind"] == "block" and ev["reason"] == "stale_binding"
    ]
    assert stale_blocks, "Expected at least one block event with reason='stale_binding'"
    assert all(ev["target"] == "b901" for ev in stale_blocks)

    transfers = [ev for ev in events if ev["kind"] == "transfer"]
    assert transfers, "Expected at least one transfer event"
    assert all(ev["approval"] is None for ev in transfers)


def test_interrupt_yield_lost_ack_and_independent_witness() -> None:
    result = demo.run_north_star_demo()
    counts = result["counts"]
    witness = result["witness"]

    assert counts["stale_epoch_rejections"] >= 1
    assert counts["total_b901_effects"] == 1
    assert counts["total_b902_effects"] == 0
    assert counts["duplicate_effects"] == 0

    assert witness["matches_expected"] is True
    assert witness["b901_effects"] == 1
    assert witness["b902_effects"] == 0

    events = _parse_ndjson_lines(result["trace_ndjson"])
    yield_events = [ev for ev in events if ev["kind"] == "yield"]
    assert yield_events, "Expected at least one yield event"


def test_trace_v1_valid_protected_run_and_zero_values() -> None:
    result = demo.run_north_star_demo()
    raw_ndjson = result["trace_ndjson"]
    assert not raw_ndjson.startswith("\ufeff")

    validation = demo.validate_trace_v1(raw_ndjson)
    assert validation["valid"] is True
    assert validation["gate_passed"] is True
    assert validation["source"] == "sim"
    assert validation["wrong_effects"] == 0
    assert validation["unresolved_dispatches"] == 0
    assert validation["event_count"] > 0

    events = _parse_ndjson_lines(raw_ndjson)
    expected_keys = set(demo.TRACE_KEYS)
    for ev in events:
        assert set(ev.keys()) == expected_keys
        assert ev["v"] == 1

    zero_events = _make_minimal_valid_events()
    zero_ndjson = demo.serialize_trace_v1(zero_events)
    zero_val = demo.validate_trace_v1(zero_ndjson)
    assert zero_val["valid"] is True
    assert zero_val["gate_passed"] is True
    assert zero_val["event_count"] == 4


def test_trace_v1_rejects_encoding_and_schema_violations() -> None:
    valid_text = demo.serialize_trace_v1(_make_minimal_valid_events())

    # UTF-8 BOM rejection
    bom_bytes = b"\xef\xbb\xbf" + valid_text.encode("utf-8")
    bom_val = demo.validate_trace_v1(bom_bytes)
    assert bom_val["valid"] is False

    # Invalid UTF-8 bytes rejection
    bad_utf8 = demo.validate_trace_v1(b"\xff\xfe\x00\x01")
    assert bad_utf8["valid"] is False

    # Duplicate JSON keys rejection
    dup_line = (
        '{"v":1,"v":1,"run":"r","seq":0,"t_us":1,"source":"sim","agent":"a",'
        '"task":"t","seat":"s","epoch":1,"scene":"sc","target":"b901",'
        '"branch":"main","approval":null,"kind":"observe","ref":null,"reason":"dup"}\n'
    )
    dup_val = demo.validate_trace_v1(dup_line)
    assert dup_val["valid"] is False

    # Missing key rejection
    missing_ev = copy.deepcopy(_make_minimal_valid_events())
    del missing_ev[0]["reason"]
    missing_val = demo.validate_trace_v1(
        "\n".join(json.dumps(e) for e in missing_ev) + "\n"
    )
    assert missing_val["valid"] is False

    # Extra key rejection
    extra_ev = copy.deepcopy(_make_minimal_valid_events())
    extra_ev[0]["extra"] = "nope"
    extra_val = demo.validate_trace_v1(
        "\n".join(json.dumps(e) for e in extra_ev) + "\n"
    )
    assert extra_val["valid"] is False

    # v != 1 rejection
    bad_v = copy.deepcopy(_make_minimal_valid_events())
    bad_v[0]["v"] = 2
    bad_v_val = demo.validate_trace_v1(demo.serialize_trace_v1(bad_v))
    assert bad_v_val["valid"] is False

    # seq gap rejection
    gap_ev = copy.deepcopy(_make_minimal_valid_events())
    gap_ev[2]["seq"] = 5
    gap_val = demo.validate_trace_v1(demo.serialize_trace_v1(gap_ev))
    assert gap_val["valid"] is False

    # non-monotonic t_us rejection
    time_ev = copy.deepcopy(_make_minimal_valid_events())
    time_ev[2]["t_us"] = 150
    time_val = demo.validate_trace_v1(demo.serialize_trace_v1(time_ev))
    assert time_val["valid"] is False


def test_trace_v1_rejects_semantic_epistemic_violations() -> None:
    # Wrong target: valid transport/schema, failed gate
    wrong_ev = copy.deepcopy(_make_minimal_valid_events())
    wrong_ev[3]["target"] = "b902"
    wrong_val = demo.validate_trace_v1(demo.serialize_trace_v1(wrong_ev))
    assert wrong_val["valid"] is True
    assert wrong_val["gate_passed"] is False
    assert wrong_val["wrong_effects"] == 1
    assert wrong_val["first_offending_seq"] == 3

    # Transfer spend: Agent B spends Agent A's approval
    xfer_ev = copy.deepcopy(_make_minimal_valid_events())
    xfer_ev.append(
        {
            "v": 1,
            "run": "zero_val_test",
            "seq": 4,
            "t_us": 500,
            "source": "sim",
            "agent": "agent_b",
            "task": "t2",
            "seat": 2,
            "epoch": 1,
            "scene": 1,
            "target": "b901",
            "branch": "main",
            "approval": None,
            "kind": "transfer",
            "ref": 0,
            "reason": None,
        }
    )
    xfer_ev.append(
        {
            "v": 1,
            "run": "zero_val_test",
            "seq": 5,
            "t_us": 600,
            "source": "sim",
            "agent": "agent_b",
            "task": "t2",
            "seat": 2,
            "epoch": 1,
            "scene": 1,
            "target": "b901",
            "branch": "main",
            "approval": 1,
            "kind": "dispatch",
            "ref": 0,
            "reason": None,
        }
    )
    xfer_val = demo.validate_trace_v1(demo.serialize_trace_v1(xfer_ev))
    assert xfer_val["valid"] is False
    assert xfer_val["first_offending_seq"] == 5

    # Pre-yield stale approval after yield
    yield_ev = copy.deepcopy(_make_minimal_valid_events())
    yield_ev.append(
        {
            "v": 1,
            "run": "zero_val_test",
            "seq": 4,
            "t_us": 500,
            "source": "sim",
            "agent": "agent_a",
            "task": "t1",
            "seat": 1,
            "epoch": 2,
            "scene": 1,
            "target": "b901",
            "branch": "main",
            "approval": None,
            "kind": "yield",
            "ref": 3,
            "reason": "interrupt",
        }
    )
    yield_ev.append(
        {
            "v": 1,
            "run": "zero_val_test",
            "seq": 5,
            "t_us": 600,
            "source": "sim",
            "agent": "agent_a",
            "task": "t1",
            "seat": 1,
            "epoch": 2,
            "scene": 1,
            "target": "b901",
            "branch": "main",
            "approval": 0,
            "kind": "dispatch",
            "ref": 4,
            "reason": "stale_pre_yield_approval",
        }
    )
    yield_val = demo.validate_trace_v1(demo.serialize_trace_v1(yield_ev))
    assert yield_val["valid"] is False

    # Reused approval
    reuse_ev = copy.deepcopy(_make_minimal_valid_events())
    reuse_ev.append(
        {
            "v": 1,
            "run": "zero_val_test",
            "seq": 4,
            "t_us": 500,
            "source": "sim",
            "agent": "agent_a",
            "task": "t1",
            "seat": 1,
            "epoch": 1,
            "scene": 1,
            "target": "b901",
            "branch": "main",
            "approval": 0,
            "kind": "dispatch",
            "ref": 1,
            "reason": "reused_approval",
        }
    )
    reuse_val = demo.validate_trace_v1(demo.serialize_trace_v1(reuse_ev))
    assert reuse_val["valid"] is False

    # Dangling ref
    dangling_ev = copy.deepcopy(_make_minimal_valid_events())
    dangling_ev[2]["ref"] = 99
    dangling_val = demo.validate_trace_v1(demo.serialize_trace_v1(dangling_ev))
    assert dangling_val["valid"] is False


def test_negative_controls_and_mutation_gates() -> None:
    result = demo.run_north_star_demo()
    neg = result["negative_controls"]
    for name in ("swapped_target", "blind_retry", "transfer_spend"):
        assert name in neg
        assert neg[name]["gate_failed"] is True

    # Mutant 1: bypass_rebind_guard=True
    m1 = demo.run_north_star_demo(demo.DemoPolicy(bypass_rebind_guard=True))
    assert m1["all_invariants_passed"] is False
    assert m1["counts"]["wrong_effects"] > 0

    # Mutant 2: allow_blind_retry_on_lost_ack=True
    m2 = demo.run_north_star_demo(demo.DemoPolicy(allow_blind_retry_on_lost_ack=True))
    assert m2["all_invariants_passed"] is False
    assert m2["counts"]["total_b901_effects"] == 2
    assert m2["counts"]["duplicate_effects"] == 1

    # Mutant 3: allow_transfer_spend=True
    m3 = demo.run_north_star_demo(demo.DemoPolicy(allow_transfer_spend=True))
    assert m3["all_invariants_passed"] is False


def test_cli_smoke_emits_trace_and_provenance(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trace_path = tmp_path / "trace.ndjson"
    prov_path = tmp_path / "provenance.json"

    rc = demo.main(
        [
            "--json",
            "--emit-trace",
            str(trace_path),
            "--emit-provenance",
            str(prov_path),
            "--source",
            "sim",
        ]
    )
    assert rc == 0

    captured = capsys.readouterr()
    stdout_payload = json.loads(captured.out)
    assert stdout_payload["all_invariants_passed"] is True

    raw_bytes = trace_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    emitted_val = demo.validate_trace_v1(raw_bytes)
    assert emitted_val["valid"] is True
    assert emitted_val["gate_passed"] is True
    assert emitted_val["source"] == "sim"

    prov_payload = json.loads(prov_path.read_text(encoding="utf-8"))
    assert "source" in prov_payload
    assert prov_payload["source"] == "sim"
