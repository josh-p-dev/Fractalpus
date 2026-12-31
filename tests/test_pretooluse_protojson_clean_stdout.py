"""Behavioral tests verifying Antigravity PreToolUse hooks emit only protojson fields."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from hooks._hook_envelope import ANTIGRAVITY_PROTOJSON_FIELDS

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_hook(script_rel: str, payload: dict, extra_args: tuple[str, ...] = ()) -> tuple[int, dict]:
    script = REPO_ROOT / script_rel
    proc = subprocess.run(
        [sys.executable, "-B", str(script), *extra_args],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    raw = proc.stdout.strip()
    parsed = json.loads(raw) if raw else {}
    assert isinstance(parsed, dict), f"expected JSON dict, got {type(parsed).__name__}: {raw!r}"
    return proc.returncode, parsed


def test_guard_universal_safety_antigravity_protojson_and_deny() -> None:
    allow_payload = {
        "conversationId": "11111111-1111-1111-1111-111111111111",
        "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
    }
    rc, resp = _run_hook("hooks/guard_universal_safety.py", allow_payload)
    assert rc == 0
    assert set(resp.keys()) <= ANTIGRAVITY_PROTOJSON_FIELDS
    assert resp.get("decision") == "allow"

    deny_payload = {
        "conversationId": "11111111-1111-1111-1111-111111111111",
        "toolCall": {"name": "run_command", "args": {"CommandLine": "git push --force origin main"}},
    }
    rc, resp = _run_hook("hooks/guard_universal_safety.py", deny_payload)
    assert rc == 0
    assert set(resp.keys()) <= ANTIGRAVITY_PROTOJSON_FIELDS
    assert resp.get("decision") == "deny"
    assert resp.get("reason")


def test_fractal_topology_guard_antigravity_protojson(tmp_path: Path) -> None:
    payload = {
        "conversationId": "22222222-2222-2222-2222-222222222222",
        "workspacePaths": [str(tmp_path)],
        "toolCall": {"name": "run_command", "args": {"CommandLine": "echo ok"}},
    }
    rc, resp = _run_hook("hooks/fractal_topology_guard.py", payload)
    assert rc == 0
    assert set(resp.keys()) <= ANTIGRAVITY_PROTOJSON_FIELDS


def test_dogfood_telemetry_hook_antigravity_pre_protojson(tmp_path: Path) -> None:
    payload = {
        "conversationId": "33333333-3333-3333-3333-333333333333",
        "workspacePaths": [str(tmp_path)],
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "pytest -k narrow_test"},
        },
    }
    rc, resp = _run_hook("hooks/dogfood_telemetry_hook.py", payload, extra_args=("--event", "pre"))
    assert rc == 0
    assert set(resp.keys()) <= ANTIGRAVITY_PROTOJSON_FIELDS
    assert "additionalContext" not in resp


def test_dogfood_telemetry_hook_format_advisory_output_harness_isolation() -> None:
    from hooks import dogfood_telemetry_hook

    advisories = [{"scar_id": "test-scar", "trigger": "pytest -k", "advisory": "Run full suite."}]
    ag_out = dogfood_telemetry_hook._format_advisory_output(
        advisories, antibody_mode=True, is_antigravity=True
    )
    assert ag_out is not None
    ag_resp = json.loads(ag_out)
    assert set(ag_resp.keys()) <= ANTIGRAVITY_PROTOJSON_FIELDS
    assert "systemMessage" in ag_resp
    assert "additionalContext" not in ag_resp

    codex_out = dogfood_telemetry_hook._format_advisory_output(
        advisories, antibody_mode=True, is_antigravity=False
    )
    assert codex_out is not None
    codex_resp = json.loads(codex_out)
    assert "additionalContext" in codex_resp
