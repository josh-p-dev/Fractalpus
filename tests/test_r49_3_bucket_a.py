"""Bucket-A enforcement and the successful-edit hook boundary."""

import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus import oss_shield
from fractalpus.octopus_reflexes.ledger import summarize_organ_ledger
from hooks.guards.octopus_quality_reflex_guard import evaluate_pre_tool_use


@pytest.mark.parametrize(
    ("tool", "key", "command", "rule"),
    [
        ("Bash", "command", "echo ghp_" + "x" * 36, "SEC-GHP"),
        ("shell", "cmd", "echo sk-" + "a" * 32, "SEC-SK"),
        ("run_command", "CommandLine", "echo a >> 'dir with spaces/.env.local'", "SEC-PATH"),
        ("powershell", "script", 'echo value >".env"', "SEC-PATH"),
        ("Bash", "command", ["bash", "-c", "echo ok>.env"], "SEC-PATH"),
    ],
)
def test_shell_input_cannot_hide_behind_an_explicit_diff(tmp_path, tool, key, command, rule):
    result = evaluate_pre_tool_use({
        "cwd": str(tmp_path),
        "tool_name": tool,
        "tool_input": {key: command, "diff_text": "+harmless"},
    })
    assert result["decision"] == "block"
    assert rule in result["reason"]
    assert "x" * 36 not in json.dumps(result)
    assert "a" * 32 not in json.dumps(result)


def test_scanner_import_failure_denies_env_write(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "fractalpus.octopus_reflexes.fast_reflex", None)
    result = evaluate_pre_tool_use({
        "cwd": str(tmp_path),
        "tool_name": "Write",
        "tool_input": {"file_path": ".env", "content": "NAME=value"},
    })
    assert result["decision"] == "block"
    assert "ModuleNotFoundError" in result["reason"]


def test_unexpected_scanner_error_denies_without_echoing_input(tmp_path, monkeypatch):
    def broken_scan(text, **kwargs):
        raise RuntimeError(text)

    monkeypatch.setattr(oss_shield, "scan_text", broken_scan)
    result = evaluate_pre_tool_use({
        "cwd": str(tmp_path),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "echo confidential"}},
    })
    assert result["decision"] == "block"
    assert "RuntimeError" in result["reason"]
    assert "confidential" not in json.dumps(result)


def run_hook(tmp_path, script, payload):
    hook = Path(__file__).resolve().parents[1] / "hooks" / script
    return subprocess.run(
        [sys.executable, "-B", "-I", str(hook)],
        cwd=tmp_path,
        input=json.dumps({"cwd": str(tmp_path), "level": "L3", **payload}),
        capture_output=True, text=True, check=True,
    )


def test_direct_hook_denies_secret_and_allows_safe_redirect(tmp_path):
    for cmd, verdict in (("echo ghp_" + "s" * 36, "deny"), ("echo ok > .env.example", "allow")):
        proc = run_hook(tmp_path, "fractal_topology_guard.py", {
            "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
        })
        assert json.loads(proc.stdout)["decision"] == verdict, proc.stderr


def test_bash_raw_string_is_scanned_without_a_file_target(tmp_path):
    result = evaluate_pre_tool_use({
        "cwd": str(tmp_path),
        "tool_name": "Bash",
        "tool_input": "echo ghp_" + "A" * 36,
    })
    assert result["decision"] == "block"
    assert "SEC-GHP" in result["reason"]


def test_post_tool_uses_saved_source_only_on_success(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    target = tmp_path / "test_policy.py"
    target.write_text("def test_policy(items):\n    assert len(items) == 9\n", encoding="utf-8")
    payload = {
        "ledger_path": str(ledger),
        "tool_name": "Edit",
        "tool_input": {"file_path": str(target), "new_string": "pass"},
    }
    run_hook(tmp_path, "post_tool_use.py", {**payload, "tool_response": {"is_error": True}})
    assert not ledger.exists()
    proc = run_hook(tmp_path, "post_tool_use.py", {**payload, "tool_response": {"exit_code": 0}})
    assert "TDD_THEATER" in proc.stderr
    totals = summarize_organ_ledger(ledger)
    assert totals["elegance_gate"]["effective"] == 1
    assert totals["anti_sandbag_auditor"]["effective"] == 1
