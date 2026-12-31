"""Behavioral schema-parity tests for PreInvocationHookResult (#5853)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.crucibles.live_contract_canaries import (
    validate_pre_invocation_hook_result,
)
from hooks import _hook_envelope as envelope
from hooks import pre_invocation_dispatcher as dispatcher

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DISPATCHER_PATH = _REPO_ROOT / "hooks" / "pre_invocation_dispatcher.py"


@pytest.mark.parametrize("invocation_num", [1, 2])
def test_pre_invocation_dispatcher_cli_schema_parity(invocation_num: int) -> None:
    payload = {
        "lastUserInput": "check status",
        "invocationNum": invocation_num,
        "cwd": str(_REPO_ROOT),
        "workspacePaths": [str(_REPO_ROOT)],
    }
    proc = subprocess.run(
        [sys.executable, "-B", str(_DISPATCHER_PATH)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=str(_REPO_ROOT),
        env={
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "FRACTALPUS_DISABLE_HOOK_DAEMON": "1",
            "FRACTALPUS_DISABLE_NATIVE_HOOKS": "1",
            "SYSTEMROOT": str(Path.home().anchor or "C:\\") + "Windows",
        },
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    parsed = json.loads(proc.stdout.strip())
    ok, errors = validate_pre_invocation_hook_result(parsed)
    assert ok, errors
    assert "terminationBehavior" not in parsed


def test_format_hook_response_pre_invocation_schema_parity() -> None:
    resp_with_msg = envelope.format_hook_response(
        event_type=envelope.EventType.PRE_INVOCATION,
        harness=envelope.Harness.ANTIGRAVITY,
        system_message="hello world",
    )
    ok, errors = validate_pre_invocation_hook_result(resp_with_msg)
    assert ok, errors
    assert "terminationBehavior" not in resp_with_msg
    assert resp_with_msg["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"] == "hello world"

    resp_empty = envelope.format_hook_response(
        event_type=envelope.EventType.PRE_INVOCATION,
        harness=envelope.Harness.ANTIGRAVITY,
    )
    assert resp_empty == {}
    ok_empty, errors_empty = validate_pre_invocation_hook_result(resp_empty)
    assert ok_empty, errors_empty


def test_normalize_inject_step_handles_missing_and_none_metadata() -> None:
    missing = dispatcher._normalize_inject_step({"systemMessage": {"systemMessage": "alpha"}})
    assert missing is not None
    assert missing["systemMessage"]["metadata"] == {"user_markdown": "alpha"}

    none_meta = dispatcher._normalize_inject_step(
        {"systemMessage": {"systemMessage": "beta", "metadata": None}}
    )
    assert none_meta is not None
    assert none_meta["systemMessage"]["metadata"] == {"user_markdown": "beta"}

    non_str_md = dispatcher._normalize_inject_step(
        {"systemMessage": {"systemMessage": "gamma", "metadata": {"user_markdown": 123, "extra": True}}}
    )
    assert non_str_md is not None
    assert non_str_md["systemMessage"]["metadata"] == {"user_markdown": "gamma", "extra": True}

    assert dispatcher._normalize_inject_step("not-a-dict") is None
