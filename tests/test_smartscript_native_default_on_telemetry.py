"""Behavioral tests for default-ON SmartScript native .blood fast-path and telemetry."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fractalpus.smartscripts.dag_executor import HybridDagExecutor
from fractalpus.smartscripts.runtime import SmartScriptRuntime
from fractalpus.telemetry.compounding_scorecard import (
    collect_compounding_scorecard,
    format_compounding_scorecard,
)


def _make_v2_plan(workflow_id: str = "wf-native-default-on") -> dict:
    return {
        "schema_version": "smartscript.v2",
        "plan_id": workflow_id,
        "nodes": [
            {
                "id": "echo_step",
                "kind": "det",
                "depends_on": [],
                "spec": {
                    "command": [
                        sys.executable,
                        "-c",
                        "print('native-default-on-ok')",
                    ],
                },
            }
        ],
    }


def test_default_on_native_fast_path_fail_closed_fallback_and_receipt(tmp_path: Path) -> None:
    """Default SmartScriptRuntime.execute_v2_dag tries native .blood first, falls back cleanly, and emits a $0 receipt."""
    runtime = SmartScriptRuntime(store_dir=tmp_path / ".ops" / "smartscripts")
    assert runtime.prefer_native is True

    default_executor = HybridDagExecutor(repo_root=tmp_path)
    assert default_executor.prefer_native is True

    plan = _make_v2_plan()
    missing_bin = tmp_path / "does_not_exist_smartscripts_runtime.exe"

    receipt = runtime.execute_v2_dag(
        plan,
        native_bin=missing_bin,
        repo_root=tmp_path,
    )
    assert receipt.status == "ok"
    assert isinstance(receipt.native_blood, bool)
    assert receipt.native_blood is False
    assert receipt.native_fallback_reason

    receipts_file = tmp_path / ".ops" / "smartscripts" / "receipts.jsonl"
    assert receipts_file.is_file()
    lines = [
        json.loads(line)
        for line in receipts_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 1
    entry = lines[0]
    assert entry["script_id"] == "wf-native-default-on"
    assert entry["status"] == "ok"
    assert entry["cost_usd"] == 0.0
    assert entry["tokens_used"] == 0
    assert entry["native_blood"] is False
    assert entry["dry_run"] is False
    assert isinstance(entry["elapsed_ms"], (int, float))
    assert entry["elapsed_ms"] >= 0.0


def test_compounding_scorecard_upgrades_from_unmeasured_to_live_verified(tmp_path: Path) -> None:
    """Scorecard reports unmeasured with 0 receipts, then live_verified after a real execution."""
    before_report = collect_compounding_scorecard(tmp_path)
    before_metric = before_report["metrics"]["smartscript_zero_token_hit_rate"]
    assert before_metric["evidence_level"] == "unmeasured"
    assert before_metric["current"] is None
    assert before_metric["receipt_count"] == 0
    assert before_metric["native_blood_hit_rate"] is None
    assert before_report["metrics"]["smartscript_hit_rate"]["evidence_level"] == "unmeasured"

    runtime = SmartScriptRuntime(store_dir=tmp_path / ".ops" / "smartscripts")
    receipt = runtime.execute_v2_dag(
        _make_v2_plan("wf-scorecard-live"),
        native_bin=tmp_path / "missing_native.exe",
        repo_root=tmp_path,
    )
    assert receipt.status == "ok"

    after_report = collect_compounding_scorecard(tmp_path)
    after_metric = after_report["metrics"]["smartscript_zero_token_hit_rate"]
    assert after_metric["evidence_level"] == "live_verified"
    assert after_metric["current"] == 100.0
    assert after_metric["receipt_count"] == 1
    assert after_metric["zero_token_hits"] == 1
    assert after_metric["native_blood_hit_rate"] == 0.0
    assert after_metric["unit"] == "%"
    assert after_report["metrics"]["smartscript_hit_rate"]["evidence_level"] == "live_verified"
    assert after_report["metrics"]["smartscript_hit_rate"]["current"] == 100.0

    formatted = format_compounding_scorecard(after_report)
    assert "SmartScript zero-token hit rate: 100.0 % (1 receipts, native .blood: 0.0%)" in formatted


def test_compounding_scorecard_skips_dry_run_and_computes_exact_rates(tmp_path: Path) -> None:
    """Scorecard skips dry-run receipts and computes exact zero-token and native_blood rates."""
    smartscripts_dir = tmp_path / ".ops" / "smartscripts"
    smartscripts_dir.mkdir(parents=True)
    receipts_file = smartscripts_dir / "receipts.jsonl"

    rows = [
        {
            "script_id": "dry-1",
            "status": "ok",
            "cost_usd": 0.0,
            "tokens_used": 0,
            "native_blood": True,
            "dry_run": True,
            "elapsed_ms": 1.2,
        },
        {
            "script_id": "dry-2",
            "status": "ok",
            "cost_usd": 0.0,
            "tokens_used": 0,
            "native_blood": True,
            "execution_mode": "dry_run",
            "elapsed_ms": 1.5,
        },
        {
            "script_id": "real-1",
            "status": "ok",
            "cost_usd": 0.0,
            "tokens_used": 0,
            "native_blood": True,
            "dry_run": False,
            "elapsed_ms": 2.0,
        },
        {
            "script_id": "real-2",
            "status": "ok",
            "cost_usd": 0.0,
            "tokens_used": 0,
            "native_blood": False,
            "dry_run": False,
            "elapsed_ms": 4.0,
        },
        {
            "script_id": "real-3",
            "status": "error",
            "cost_usd": 0.0,
            "tokens_used": 0,
            "native_blood": False,
            "dry_run": False,
            "elapsed_ms": 3.0,
        },
    ]
    receipts_file.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )

    report = collect_compounding_scorecard(tmp_path)
    metric = report["metrics"]["smartscript_zero_token_hit_rate"]
    assert metric["evidence_level"] == "live_verified"
    assert metric["receipt_count"] == 3
    assert metric["zero_token_hits"] == 2
    assert metric["native_blood_hits"] == 1
    assert metric["current"] == 66.67
    assert metric["native_blood_hit_rate"] == 33.33
