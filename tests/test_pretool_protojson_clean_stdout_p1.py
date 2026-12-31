"""Behavioral contract tests for strict Antigravity PreToolUse protojson stdout keys.

Ensures hooks/pre_tool_use_dispatcher.py emits only valid PreToolUseHookResult keys
(decision, reason, permissionOverrides, overwrite) on Antigravity stdout, while
leaving Codex and Claude Code responses untouched.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DISPATCHER_PATH = REPO_ROOT / "hooks" / "pre_tool_use_dispatcher.py"
ALLOWED_PROTOJSON_KEYS = frozenset({"decision", "reason", "permissionOverrides", "overwrite"})


def _load_dispatcher_module() -> Any:
    spec = importlib.util.spec_from_file_location("pre_tool_use_dispatcher_uq3", DISPATCHER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_dispatcher_isolated(stdin_text: str) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(DISPATCHER_PATH)],
        input=stdin_text.encode("utf-8"),
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"expected rc=0, got {proc.returncode}; stderr={proc.stderr!r}"
    stdout = proc.stdout.decode("utf-8").strip()
    assert stdout, "expected JSON object on stdout"
    data = json.loads(stdout)
    assert isinstance(data, dict), f"expected JSON object, got {type(data).__name__}"
    return data


@pytest.mark.parametrize(
    ("name", "raw_input", "expect_deny"),
    [
        ("empty_stdin", "", False),
        ("empty_object", "{}", False),
        ("malformed_json", "{not-valid-json", True),
        ("json_array", '["not", "an", "object"]', True),
        ("json_string", '"plain-string"', True),
        (
            "antigravity_allow",
            json.dumps(
                {
                    "harness": "antigravity",
                    "toolCall": {
                        "toolName": "read_file",
                        "args": {"Path": "README.md"},
                    },
                    "conversationId": "conv-uq3-allow",
                }
            ),
            False,
        ),
        (
            "antigravity_deny_rm_rf",
            json.dumps(
                {
                    "harness": "antigravity",
                    "toolCall": {
                        "toolName": "run_command",
                        "args": {"CommandLine": "rm -rf /"},
                    },
                    "conversationId": "conv-uq3-deny",
                }
            ),
            True,
        ),
    ],
)
def test_subprocess_isolated_stdout_keys_strictly_allowed(
    name: str,
    raw_input: str,
    expect_deny: bool,
) -> None:
    data = _run_dispatcher_isolated(raw_input)
    unknown = set(data.keys()) - ALLOWED_PROTOJSON_KEYS
    assert not unknown, f"{name}: unexpected top-level protojson keys: {sorted(unknown)}"
    if expect_deny:
        assert data.get("decision") == "deny", f"{name}: expected decision=deny, got {data!r}"


def test_sanitize_strips_unknown_keys_for_antigravity_generic_cursor() -> None:
    mod = _load_dispatcher_module()
    env = mod._get_envelope()
    noisy = {
        "decision": "allow",
        "reason": "ok",
        "permissionOverrides": {"allow": ["read"]},
        "overwrite": {"tool_input": {}},
        "additionalContext": "extra context",
        "systemMessage": "sys note",
        "hookSpecificOutput": {"permissionDecision": "allow"},
        "symbolGuard": {"hits": []},
        "injectSteps": [{"prompt": "hi"}],
        "arbitraryFutureField": 123,
    }
    for harness in (env.Harness.ANTIGRAVITY, env.Harness.GENERIC, env.Harness.CURSOR):
        out = mod._sanitize_pre_tool_use_response(noisy, harness)
        assert set(out.keys()) <= ALLOWED_PROTOJSON_KEYS
        assert "decision" in out and out["decision"] == "allow"
        assert "reason" in out and out["reason"] == "ok"
        assert "permissionOverrides" in out
        assert "overwrite" in out


def test_sanitize_synthesizes_deny_decision_and_fallback_reason() -> None:
    mod = _load_dispatcher_module()
    env = mod._get_envelope()
    raw_deny = {
        "hookSpecificOutput": {
            "permissionDecision": "deny",
            "permissionDecisionReason": "blocked by guard",
        },
        "systemMessage": "fallback sys",
    }
    out = mod._sanitize_pre_tool_use_response(raw_deny, env.Harness.ANTIGRAVITY)
    assert set(out.keys()) <= ALLOWED_PROTOJSON_KEYS
    assert out["decision"] == "deny"
    assert out["reason"] == "blocked by guard"

    raw_deny_ac = {
        "decision": "block",
        "additionalContext": "blocked via advisory",
    }
    out_ac = mod._sanitize_pre_tool_use_response(raw_deny_ac, env.Harness.ANTIGRAVITY)
    assert set(out_ac.keys()) <= ALLOWED_PROTOJSON_KEYS
    assert out_ac["decision"] == "deny"
    assert out_ac["reason"] == "blocked via advisory"


def test_sanitize_preserves_codex_and_claude_code_untouched() -> None:
    mod = _load_dispatcher_module()
    env = mod._get_envelope()
    rich = {
        "decision": "allow",
        "additionalContext": "keep me",
        "systemMessage": "keep sys",
        "hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "nested"},
        "symbolGuard": {"status": "ok"},
    }
    for harness in (env.Harness.CODEX, env.Harness.CLAUDE_CODE):
        out = mod._sanitize_pre_tool_use_response(rich, harness)
        assert out == rich


def test_dispatch_pre_tool_use_antigravity_strips_advisories_and_codex_preserves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_dispatcher_module()
    noisy_advisory = {
        "additionalContext": "advisory context",
        "systemMessage": "advisory system message",
        "symbolGuard": {"warnings": ["w1"]},
    }
    monkeypatch.setattr(mod, "_run_universal_safety_guard", lambda _p, _e: None)
    monkeypatch.setattr(mod, "_run_anti_crawler_guard", lambda _p, _e: noisy_advisory)
    monkeypatch.setattr(mod, "_run_shift_staleness_pre_tool_use", lambda _p: None)
    monkeypatch.setattr(mod, "_run_plan_contract_gate", lambda _p, _e: None)
    monkeypatch.setattr(mod, "_run_post_native_autonomic_guards", lambda *_a, **_k: None)
    monkeypatch.setattr(mod, "_run_pre_tool_use_cells", lambda *_a, **_k: None)
    monkeypatch.setattr(mod, "_run_composition_reflex_pre_tool_use", lambda *_a, **_k: None)
    monkeypatch.setattr(mod, "_run_skills_mesh_pre_tool_use", lambda *_a, **_k: "")

    ag_resp = mod.dispatch_pre_tool_use(
        {
            "harness": "antigravity",
            "toolCall": {
                "toolName": "read_file",
                "args": {"Path": "README.md"},
            },
            "conversationId": "conv-uq3-dispatch",
        },
        allow_native=False,
    )
    assert set(ag_resp.keys()) <= ALLOWED_PROTOJSON_KEYS
    assert ag_resp.get("decision") == "allow"

    codex_resp = mod.dispatch_pre_tool_use(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "echo ok"},
            "transcript_path": ".codex/sessions/sample.jsonl",
        },
        allow_native=False,
    )
    assert "hookSpecificOutput" in codex_resp or "additionalContext" in codex_resp
