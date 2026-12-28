"""Fast CI-safe unit tests for scripts/bench_v16_live_receipts.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
from unittest.mock import patch

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "bench_v16_live_receipts.py"


def _load_bench_module():
    spec = importlib.util.spec_from_file_location("bench_v16_live_receipts", str(SCRIPT_PATH))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _sample_receipt(status: str = "pass") -> dict:
    return {
        "schema_version": "v16_core_crucible_receipts.v1",
        "git_sha": "abc123def456",
        "timestamp_utc": "2026-12-28T00:00:00+00:00",
        "python_version": "3.13.0",
        "platform": "TestOS",
        "fractalpus_version": "5.3.7",
        "session_start_hook": {
            "status": status,
            "runs_requested": 10,
            "runs_ms": [40.0, 42.0, 45.0, 48.0, 50.0, 52.0, 55.0, 58.0, 60.0, 65.0],
            "exit_codes": [0] * 10,
            "min_ms": 40.0,
            "median_ms": 51.0,
            "p95_ms": 62.75,
            "max_ms": 65.0,
            "baseline_ms": 59000.0,
            "target_ms": 100.0,
            "speedup_vs_baseline": 1156.86,
            "target_met": True,
            "has_current_md": True,
            "error": None,
        },
        "cli_warp_speed": {
            "status": status,
            "invocation_mode": "python -m fractalpus",
            "console_entrypoint_present": True,
            "fractalpus_version": "5.3.7",
            "git_sha": "abc123def456",
            "warm_runs_per_command": 5,
            "commands": {
                "--help": {
                    "command": "fractalpus --help",
                    "status": status,
                    "cold_ms": 180.0,
                    "warm_runs_ms": [120.0, 121.0, 122.0, 125.0, 130.0],
                    "warm_min_ms": 120.0,
                    "warm_median_ms": 122.0,
                    "warm_p95_ms": 129.0,
                    "warm_max_ms": 130.0,
                    "exit_codes": [0, 0, 0, 0, 0, 0],
                    "error": None,
                }
            },
        },
        "smartscript_jev_openrouter": {
            "status": status,
            "smartscript_depot": {
                "status": status,
                "available": True,
                "version": "0.1.0",
                "smartscript_base_ok": True,
                "error": None,
            },
            "hosted_jev": {
                "status": status,
                "model": "jev-1.16.0",
                "call_id": "jev-live-test-001",
                "latency_ms": 123.4,
                "error": None,
            },
            "openrouter_floor": {
                "status": status,
                "requested_model": "deepseek/deepseek-v4.1-flash-1214:floor",
                "served_model": "deepseek/deepseek-v4.1-flash-1214",
                "latency_ms": 456.7,
                "input_tokens": 12,
                "output_tokens": 8,
                "cost_usd": 0.00001,
                "error": None,
            },
            "agentic_engine": {
                "status": status,
                "served_model": "deepseek/deepseek-v4.1-flash-1214",
                "jev_call_ids": ["jev-live-test-001"],
                "turns": 1,
                "tools_invoked": [],
                "cache_hits": 0,
                "latency_ms": 500.0,
                "answer_snippet": "pyproject.toml",
                "error": None,
            },
        },
        "doctrine_and_handoff": {
            "status": status,
            "checks": {
                "doctrine_show": {
                    "command": "fractalpus doctrine show --repo <REPO_ROOT> --json",
                    "status": status,
                    "exit_code": 0,
                    "elapsed_ms": 210.0,
                    "principle_count": 3,
                    "output_snippet": "{}",
                    "error": None,
                }
            },
        },
    }


def test_compute_latency_stats_and_speedup():
    mod = _load_bench_module()
    stats = mod.compute_latency_stats([10.0, 20.0, 30.0, 40.0, 100.0], baseline_ms=59000.0)
    assert stats["min_ms"] == 10.0
    assert stats["median_ms"] == 30.0
    assert stats["max_ms"] == 100.0
    assert stats["p95_ms"] == 88.0
    assert stats["speedup_vs_baseline"] == round(59000.0 / 30.0, 2)


def test_check_schema_pass_and_fail(tmp_path: Path, capsys):
    mod = _load_bench_module()
    good_file = tmp_path / "good.json"
    good_file.write_text(json.dumps(_sample_receipt()), encoding="utf-8")
    assert mod.main(["--check-schema", str(good_file)]) == 0
    assert "SCHEMA OK" in capsys.readouterr().out

    bad_payload = _sample_receipt()
    del bad_payload["cli_warp_speed"]
    bad_file = tmp_path / "bad.json"
    bad_file.write_text(json.dumps(bad_payload), encoding="utf-8")
    assert mod.main(["--check-schema", str(bad_file)]) == 1
    assert "cli_warp_speed" in capsys.readouterr().err


def test_render_markdown_standalone_and_merged_bloodshot(tmp_path: Path, capsys):
    mod = _load_bench_module()
    receipt_file = tmp_path / "receipt.json"
    receipt_file.write_text(json.dumps(_sample_receipt()), encoding="utf-8")

    # Standalone
    assert mod.main(["--render-markdown", "--input-json", str(receipt_file)]) == 0
    md_solo = capsys.readouterr().out
    assert "## 1. SessionStart Hook Latency" in md_solo
    assert "## 2. CLI Warp Speed (V16-3)" in md_solo
    assert "## 3. SmartScript-Depot + Hosted Jev + OpenRouter `:floor`" in md_solo
    assert "## 4. Living Doctrine (#3747) & Lossless Shift Handoff (#3773)" in md_solo
    assert "## 5. Bloodshot Render Benchmark" not in md_solo

    # Missing bloodshot file must not fail
    missing_bs = tmp_path / "absent.json"
    assert (
        mod.main(
            [
                "--render-markdown",
                "--input-json",
                str(receipt_file),
                "--merge-bloodshot-json",
                str(missing_bs),
            ]
        )
        == 0
    )
    assert "## 5. Bloodshot Render Benchmark" not in capsys.readouterr().out

    # Present bloodshot file merges cleanly
    bs_file = tmp_path / "bloodshot.json"
    bs_file.write_text(json.dumps({"status": "pass", "frames_rendered": 12}), encoding="utf-8")
    assert (
        mod.main(
            [
                "--render-markdown",
                "--input-json",
                str(receipt_file),
                "--merge-bloodshot-json",
                str(bs_file),
            ]
        )
        == 0
    )
    md_merged = capsys.readouterr().out
    assert "## 5. Bloodshot Render Benchmark (Merged)" in md_merged
    assert "`frames_rendered`" in md_merged


def test_honest_failure_serialization_and_scrubbing(tmp_path: Path):
    mod = _load_bench_module()
    fake_user_path = "C:\\Users\\" + "alice\\secret"
    fake_sk = "sk-" + "1234567890abcdef"
    scrubbed = mod.scrub_text(
        f"Bearer abcdefghijklmnop {fake_user_path} {fake_sk}",
        repo_root=tmp_path,
    )
    assert "abcdefghijklmnop" not in scrubbed
    assert fake_sk not in scrubbed
    assert "alice" not in scrubbed
    assert "<USER_HOME>" in scrubbed

    fake_boom_sk = "sk-" + "secret123456789"
    with patch.object(
        mod,
        "_run_timed_subprocess",
        return_value=(1, 15.5, "", f"boom {fake_boom_sk}", None),
    ):
        (tmp_path / "hooks").mkdir()
        (tmp_path / "hooks" / "session_start.py").write_text("# stub\n", encoding="utf-8")
        res = mod.bench_session_start_hook(tmp_path, runs=2)
    assert res["status"] == "failed"
    assert res["exit_codes"] == [1, 1]
    assert res["target_met"] is False
    assert fake_boom_sk not in (res["error"] or "")
    assert mod.validate_receipt_schema(_sample_receipt(status="failed")) == []
