from __future__ import annotations

import argparse
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus_cells import done_cmd_cell
from fractalpus.rsi.telemetry_miner import (
    MASTTag,
    SanitizedTraceRecord,
    TelemetryMiner,
    bucket_structured_errors,
)


def _fake_win_home() -> str:
    return "C:" + "\\Users" + "\\alice\\secret_dir"


def _fake_posix_home() -> str:
    return "/home" + "/alice/work"


def _fake_token() -> str:
    return "ghp_" + "1234567890abcdef"


def _fake_kv_secret() -> str:
    return "token=" + "super_secret_value"


def test_enqueue_done_audit_recheck_emits_structured_sanitized_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr(
        done_cmd_cell,
        "_emit_cell_decision_effect",
        lambda **kwargs: emitted.append(kwargs),
    )

    done_path = tmp_path / "slot_a" / "DONE.json"
    done_data = {
        "conversation_id": "cid-bb2-1",
        "slot": "slot_a",
        "verification": {"exit_code": 2},
    }
    audit_result = {
        "status": "mismatch",
        "claims_match_receipts": False,
        "unit_only_claiming_live": True,
        "missing_deliverables": ["deliverable.md"],
        "reasons": [
            f"receipt missing under {_fake_win_home()} with {_fake_token()} and {_fake_kv_secret()}"
        ],
    }

    queue_path = done_cmd_cell._enqueue_done_audit_recheck(
        tmp_path / ".ops",
        done_path=done_path,
        done_data=done_data,
        audit_result=audit_result,
        source="bus_validate",
    )
    assert queue_path is not None and queue_path.is_file()
    row = json.loads(queue_path.read_text(encoding="utf-8").strip())

    assert row["error_kind"] == "audit_mismatch_unit_claiming_live"
    assert row["exit_code"] == 2
    assert isinstance(row["exit_code"], int)
    assert row["mismatch_summary"]
    assert "alice" not in row["mismatch_summary"]
    assert _fake_token() not in row["mismatch_summary"]
    assert "super_secret_value" not in row["mismatch_summary"]
    assert "<HOME>" in row["mismatch_summary"]
    assert "<REDACTED>" in row["mismatch_summary"]

    assert emitted
    detail = emitted[-1]["detail"]
    assert detail["error_kind"] == "audit_mismatch_unit_claiming_live"
    assert detail["exit_code"] == 2
    assert "alice" not in detail["mismatch_summary"]


def test_enqueue_done_audit_recheck_does_not_collapse_ok_or_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(done_cmd_cell, "_emit_cell_decision_effect", lambda **kwargs: None)
    queue_path = done_cmd_cell._enqueue_done_audit_recheck(
        tmp_path / ".ops",
        done_path=tmp_path / "DONE.json",
        done_data={"slot": "s1"},
        audit_result={"status": "mismatch", "claims_match_receipts": False, "error_kind": "ok"},
    )
    assert queue_path is not None
    row = json.loads(queue_path.read_text(encoding="utf-8").strip())
    assert row["error_kind"] == "audit_mismatch"
    assert row["exit_code"] == 1


def test_cmd_validate_failure_and_success_emit_structured_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr(
        done_cmd_cell,
        "_emit_cell_decision_effect",
        lambda **kwargs: emitted.append(kwargs),
    )

    class _FakeBus:
        def validate_done_sentinel(self, path: Path, strict: bool = False) -> dict[str, Any]:
            if path.name == "bad_done.json":
                return {
                    "valid": False,
                    "errors": [f"missing receipt at {_fake_posix_home()} with {_fake_token()}"],
                }
            return {
                "valid": True,
                "warnings": [],
                "signal_first": False,
                "honesty_score": {},
                "astra_pass1": {"status": "not_required"},
            }

        def load_pcp_telemetry(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {}

        def _extract_telemetry_overrides(self, args: Any) -> dict[str, Any]:
            return {}

        def _merge_telemetry(self, *args: Any, **kwargs: Any) -> bool:
            return False

        def _maybe_run_jev_done_audit(self, *args: Any, **kwargs: Any) -> None:
            return None

        def _safe_dict(self, val: Any) -> dict[str, Any]:
            return val if isinstance(val, dict) else {}

        def _record_role_outcome_event(self, **kwargs: Any) -> None:
            return None

        def normalize_task_family(self, val: Any) -> str:
            return str(val or "general")

    monkeypatch.setattr(done_cmd_cell, "get_org_bus", lambda: _FakeBus())

    bad_file = tmp_path / "bad_done.json"
    bad_file.write_text("{}", encoding="utf-8")
    rc_bad = done_cmd_cell.cmd_validate(argparse.Namespace(kind="done", file=str(bad_file), strict=True))
    assert rc_bad == 1
    out_bad = json.loads(capsys.readouterr().out)
    assert out_bad["error_kind"] == "done_validation_failed"
    assert out_bad["exit_code"] == 1
    assert "alice" not in out_bad["mismatch_summary"]
    assert _fake_token() not in out_bad["mismatch_summary"]
    assert emitted[-1]["detail"]["error_kind"] == "done_validation_failed"

    good_file = tmp_path / "good_done.json"
    good_file.write_text(
        json.dumps({"conversation_id": "c1", "verification": {"exit_code": 0, "tests_failed": 0}}),
        encoding="utf-8",
    )
    rc_good = done_cmd_cell.cmd_validate(argparse.Namespace(kind="done", file=str(good_file), strict=False))
    assert rc_good == 0
    out_good = json.loads(capsys.readouterr().out)
    assert out_good["error_kind"] == "none"
    assert out_good["exit_code"] == 0
    assert out_good["mismatch_summary"] == ""
    assert emitted[-1]["detail"]["error_kind"] == "none"


def test_maybe_run_jev_done_audit_degraded_returns_structured_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeCfg:
        @staticmethod
        def resolve_jev_config(**kwargs: Any) -> dict[str, Any]:
            return {"live_hooks": {"done_audit": True}}

    class _FakeBus:
        config_loader = _FakeCfg

    monkeypatch.setattr(done_cmd_cell, "get_org_bus", lambda: _FakeBus())

    fake_adapter = types.ModuleType("jev_adapter")
    fake_adapter.compute_judgment_cache_key = lambda *a, **kw: "k"  # type: ignore[attr-defined]
    fake_gates = types.ModuleType("jev_gates")

    def _boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError(f"boom at {_fake_win_home()} {_fake_token()}")

    fake_gates.audit_done_receipt = _boom  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jev_adapter", fake_adapter)
    monkeypatch.setitem(sys.modules, "jev_gates", fake_gates)

    res = done_cmd_cell._maybe_run_jev_done_audit(tmp_path / "DONE.json", {"slot": "s1"})
    assert isinstance(res, dict)
    assert res["status"] == "degraded"
    assert res["error_kind"] == "jev_audit_error"
    assert res["exit_code"] == 1
    assert "alice" not in res["mismatch_summary"]
    assert _fake_token() not in res["mismatch_summary"]


def test_sanitized_trace_record_legacy_from_dict_defaults() -> None:
    legacy = {
        "trace_id": "trace-legacy-1",
        "wave": "w1",
        "level": "L3",
        "role": "builder",
        "model_tier": "low",
        "steps": 5,
        "ops_steps": 1,
        "strategy_steps": 4,
        "compactions": 0,
        "ci_passed": 1,
        "ci_failed": 0,
        "duration_s": 12.5,
        "status": "completed",
        "pr_merged": True,
        "mast_tags": [MASTTag.NONE.value],
        "stall_seconds": 0.0,
        "retry_count": 0,
        "gear": "default",
        "budget_utilization": 0.1,
    }
    rec = SanitizedTraceRecord.from_dict(legacy)
    assert rec.error_kind == "none"
    assert rec.exit_code == 0
    assert rec.mismatch_summary == ""
    d = rec.to_dict()
    assert d["error_kind"] == "none"
    assert d["exit_code"] == 0
    assert d["mismatch_summary"] == ""


def test_telemetry_miner_extracts_structured_errors_and_keeps_clean_success(
    tmp_path: Path,
) -> None:
    run_dir = tmp_path / "run_bb2"
    fail_leaf = run_dir / "fail_leaf"
    fail_leaf.mkdir(parents=True)
    (fail_leaf / "DONE.json").write_text(
        json.dumps(
            {
                "conversation_id": "c-fail",
                "level": "L3",
                "role": "builder",
                "status": "completed",
                "verification": {"exit_code": 3, "tests_failed": 0},
                "mismatch_summary": f"pytest exited 3 at {_fake_win_home()} {_fake_kv_secret()}",
            }
        ),
        encoding="utf-8",
    )

    clean_leaf = run_dir / "clean_leaf"
    clean_leaf.mkdir(parents=True)
    (clean_leaf / "DONE.json").write_text(
        json.dumps(
            {
                "conversation_id": "c-clean",
                "level": "L3",
                "role": "builder",
                "status": "completed",
                "verification": {"exit_code": 0, "tests_failed": 0},
            }
        ),
        encoding="utf-8",
    )

    miner = TelemetryMiner(repo_root=tmp_path)
    bundle = miner.mine_run_dirs([run_dir], cursor_path=tmp_path / "cursor.json", use_native_s0=False)
    by_id = {r.trace_id: r for r in bundle.records}

    assert by_id["c-fail"].error_kind == "verification_exit_nonzero"
    assert by_id["c-fail"].exit_code == 3
    assert "alice" not in by_id["c-fail"].mismatch_summary
    assert "super_secret_value" not in by_id["c-fail"].mismatch_summary

    assert by_id["c-clean"].error_kind == "none"
    assert by_id["c-clean"].exit_code == 0
    assert by_id["c-clean"].mismatch_summary == ""

    # Second pass reads from cursor cache and preserves structured fields.
    bundle_cached = miner.mine_run_dirs([run_dir], cursor_path=tmp_path / "cursor.json", use_native_s0=False)
    by_id_cached = {r.trace_id: r for r in bundle_cached.records}
    assert by_id_cached["c-fail"].error_kind == "verification_exit_nonzero"
    assert by_id_cached["c-fail"].exit_code == 3
    assert by_id_cached["c-clean"].error_kind == "none"


def test_bucket_structured_errors_and_mine_error_jsonl(tmp_path: Path) -> None:
    recheck_jsonl = tmp_path / "done_audit_recheck_queue.jsonl"
    post_tool_jsonl = tmp_path / "post_tool_use_telemetry.jsonl"

    recheck_rows = [
        {
            "error_kind": "audit_mismatch_unit_claiming_live",
            "exit_code": 2,
            "mismatch_summary": f"unit claimed live at {_fake_posix_home()}",
        },
        {
            # Legacy row without error_kind / exit_code / mismatch_summary
            "claims_match_receipts": False,
            "reasons": ["missing receipt"],
        },
    ]
    post_tool_rows = [
        {"status": "error", "error": f"command failed with {_fake_token()}"},
        {"status": "ok"},
    ]
    recheck_jsonl.write_text("\n".join(json.dumps(r) for r in recheck_rows) + "\n", encoding="utf-8")
    post_tool_jsonl.write_text("\n".join(json.dumps(r) for r in post_tool_rows) + "\n", encoding="utf-8")

    miner = TelemetryMiner(repo_root=tmp_path)
    buckets = miner.mine_error_jsonl([recheck_jsonl, post_tool_jsonl])

    assert buckets["audit_mismatch_unit_claiming_live"]["count"] == 1
    assert buckets["audit_mismatch_unit_claiming_live"]["exit_codes"] == [2]
    assert "alice" not in buckets["audit_mismatch_unit_claiming_live"]["sample_summaries"][0]

    assert buckets["audit_mismatch"]["count"] == 1
    assert buckets["audit_mismatch"]["exit_codes"] == [1]

    assert buckets["status_error"]["count"] == 1
    assert _fake_token() not in buckets["status_error"]["sample_summaries"][0]

    assert buckets["none"]["count"] == 1
    assert buckets["none"]["exit_codes"] == [0]

    # Direct helper call with empty list returns empty dict.
    assert bucket_structured_errors([]) == {}
