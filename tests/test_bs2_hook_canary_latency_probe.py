"""Real-subprocess behavioral tests for hooks canary latency & remediation probe (BS-2 #8215)."""

from __future__ import annotations

import json
import sys

import pytest

from fractalpus import cli
from fractalpus.doctor_cells.hook_canary_latency_probe import (
    HookCanaryLatencyReport,
    probe_hook_canary_latency,
)
from fractalpus.doctor_cells.hooks_canary import CELL_CHECKS


def _python_cmd(code: str) -> str:
    return f'"{sys.executable}" -c "{code}"'


def test_healthy_fast_hooks_measure_real_percentiles() -> None:
    hooks_config = {
        "fast-hooks": {
            "enabled": True,
            "PreToolUse": [
                {
                    "matcher": "read_file",
                    "hooks": [
                        {
                            "type": "command",
                            "command": _python_cmd("print('{}')"),
                            "timeout": 25,
                        }
                    ],
                },
                {
                    "matcher": "edit_file",
                    "hooks": [
                        {
                            "type": "command",
                            "command": _python_cmd("print('{}')"),
                            "timeout": 25,
                        }
                    ],
                },
            ],
        }
    }

    report = probe_hook_canary_latency(hooks_config, budget_ms=30000.0)

    assert isinstance(report, HookCanaryLatencyReport)
    assert report.ok is True
    assert report.latency_budget_exceeded is False
    assert report.broken_hooks == []
    assert report.remediation_commands == []
    assert report.p50_ms >= 0.0
    assert report.p95_ms >= report.p50_ms
    assert report.max_ms >= report.p95_ms
    assert report.p95_ms <= report.budget_ms
    assert report.budget_ms == 30000.0


def test_broken_hooks_identify_matcher_and_emit_remediation() -> None:
    hooks_config = {
        "PreToolUse": [
            {
                "matcher": "missing_exec_matcher",
                "command": "nonexistent_fractalpus_hook_binary_8215 --check",
                "timeout": 25,
            },
            {
                "matcher": "failing_exit_matcher",
                "command": _python_cmd("import sys; sys.stderr.write('boom'); sys.exit(3)"),
                "timeout": 25,
            },
        ]
    }

    report = probe_hook_canary_latency(hooks_config, budget_ms=30000.0)

    assert report.ok is False
    assert len(report.broken_hooks) == 2

    by_matcher = {entry["matcher"]: entry for entry in report.broken_hooks}
    assert "missing_exec_matcher" in by_matcher
    assert by_matcher["missing_exec_matcher"]["reason"] == "missing_binary"
    assert "failing_exit_matcher" in by_matcher
    assert by_matcher["failing_exit_matcher"]["reason"] == "non_zero_exit"
    assert by_matcher["failing_exit_matcher"]["exit_code"] == 3
    assert len(report.remediation_commands) >= 1
    assert any("fractalpus" in cmd for cmd in report.remediation_commands)


def test_latency_budget_breach_detected_with_real_sleep() -> None:
    hooks_config = {
        "PreToolUse": [
            {
                "matcher": "slow_hook_matcher",
                "command": _python_cmd("import time; time.sleep(0.25)"),
                "timeout": 25,
            }
        ]
    }

    report = probe_hook_canary_latency(hooks_config, budget_ms=50.0)

    assert report.ok is False
    assert report.latency_budget_exceeded is True
    assert report.p95_ms > report.budget_ms
    assert report.broken_hooks == []
    assert any("hooks.latency_probe" in cmd for cmd in report.remediation_commands)


def test_timeout_terminates_cleanly_and_reports_timeout() -> None:
    hooks_config = {
        "PreToolUse": [
            {
                "matcher": "hanging_hook_matcher",
                "command": _python_cmd("import time; time.sleep(20)"),
                "timeout": 0.25,
            }
        ]
    }

    report = probe_hook_canary_latency(hooks_config, budget_ms=30000.0)

    assert report.ok is False
    assert len(report.broken_hooks) == 1
    entry = report.broken_hooks[0]
    assert entry["matcher"] == "hanging_hook_matcher"
    assert entry["reason"] == "timeout"
    assert entry["latency_ms"] < 20000.0
    assert len(report.remediation_commands) >= 1


def test_doctor_cell_check_and_cli_live_entrypoint(tmp_path, capsys) -> None:
    assert "hooks.latency_probe" in CELL_CHECKS
    hooks_json = tmp_path / "hooks.json"
    hooks_json.write_text(
        json.dumps(
            {
                "demo": {
                    "enabled": True,
                    "PreToolUse": [
                        {
                            "matcher": "read_file",
                            "command": _python_cmd("print('{}')"),
                            "timeout": 25,
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    result = CELL_CHECKS["hooks.latency_probe"](
        tmp_path,
        {"hook_latency_budget_ms": 30000.0},
    )
    assert result["status"] == "ok"
    assert result["evidence"]["ok"] is True
    assert result["evidence"]["broken_hooks"] == []

    # Exercise live CLI entrypoint for doctor check reachability.
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["doctor", "--help"])
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert "doctor" in (captured.out + captured.err).lower()
