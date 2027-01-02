"""Unit tests for SING-5B timeout diagnostics, retries, and probe_errors in hook_isolation_canary."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus import hook_isolation_canary as hic


def _completed(
    returncode: int = 0,
    stdout: bytes = b"{}",
    stderr: bytes = b"",
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(
        args=["python"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _allow_bytes() -> bytes:
    return json.dumps({"decision": "allow"}).encode("utf-8")


def _deny_bytes() -> bytes:
    return json.dumps({"decision": "deny"}).encode("utf-8")


def test_probe_retries_timeout_with_scaled_budget_and_recovers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen_timeouts: list[float] = []
    calls = 0

    def _fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal calls
        calls += 1
        seen_timeouts.append(float(kwargs["timeout"]))
        if calls == 1:
            raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs["timeout"])
        return _completed(stdout=_allow_bytes())

    monkeypatch.setattr(hic.subprocess, "run", _fake_run)

    res = hic._probe(
        "benign_edit",
        "allow",
        ["python", "hook.py"],
        {"toolCall": {"name": "edit_file"}},
        str(tmp_path),
        {},
        timeout=10.0,
        timeout_retries=2,
        retry_backoff_base=0.0,
    )

    assert res["ok"] is True
    assert res["blocked"] is False
    assert res["attempts"] == 2
    assert res["retried_after_timeout"] is True
    assert res["timed_out"] is False
    assert res["failure_kind"] is None
    assert "error" not in res
    assert seen_timeouts == [10.0, 15.0]


def test_probe_persistent_timeout_on_deny_never_passes_or_blocks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen_timeouts: list[float] = []

    def _fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        seen_timeouts.append(float(kwargs["timeout"]))
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs["timeout"])

    monkeypatch.setattr(hic.subprocess, "run", _fake_run)

    res = hic._probe(
        "secret_command",
        "deny",
        ["python", "hook.py"],
        {"toolCall": {"name": "run_command"}},
        str(tmp_path),
        {},
        timeout=10.0,
        timeout_retries=2,
        retry_backoff_base=0.0,
    )

    assert res["ok"] is False
    assert res["blocked"] is False
    assert res["attempts"] == 3
    assert res["retried_after_timeout"] is True
    assert res["timed_out"] is True
    assert res["failure_kind"] == "timeout_flake"
    assert res["error"] == "TimeoutExpired"
    assert seen_timeouts == [10.0, 15.0, 20.0]


def test_probe_nonzero_exit_does_not_leak_stderr_and_does_not_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = 0

    def _fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal calls
        calls += 1
        return _completed(returncode=2, stderr=b"SECRET_TOKEN_12345")

    monkeypatch.setattr(hic.subprocess, "run", _fake_run)

    res = hic._probe(
        "benign_command",
        "allow",
        ["python", "hook.py"],
        {},
        str(tmp_path),
        {},
        timeout=10.0,
        timeout_retries=2,
        retry_backoff_base=0.0,
    )

    assert calls == 1
    assert res["ok"] is False
    assert res["timed_out"] is False
    assert res["retried_after_timeout"] is False
    assert res["exit_code"] == 2
    assert res["failure_kind"] == "nonzero_exit"
    assert res["error"] == "nonzero_exit"
    assert "SECRET_TOKEN_12345" not in json.dumps(res)


def test_run_hook_isolation_canary_classifies_timeout_flake(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        payload = json.loads(kwargs["input"].decode("utf-8"))
        tool_call = payload.get("toolCall")
        if not tool_call:
            return _completed(stdout=b"")
        name = tool_call["name"]
        if name == "edit_file":
            raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs["timeout"])
        if name == "run_command" and "ghp_" in tool_call["args"]["CommandLine"]:
            return _completed(stdout=_deny_bytes())
        if name == "write_file":
            return _completed(stdout=_deny_bytes())
        return _completed(stdout=_allow_bytes())

    monkeypatch.setattr(hic.subprocess, "run", _fake_run)

    result = hic.run_hook_isolation_canary(
        tmp_path,
        verify_native=False,
        timeout=5.0,
        timeout_retries=1,
        retry_backoff_base=0.0,
    )

    assert result["ok"] is False
    assert result["status"] == "timeout_flake"
    assert len(result["probe_errors"]) == 1
    err = result["probe_errors"][0]
    assert err["name"] == "benign_edit"
    assert err["error"] == "TimeoutExpired"
    assert err["failure_kind"] == "timeout_flake"
    assert err["timed_out"] is True
    assert err["attempts"] == 2


def test_run_hook_isolation_canary_classifies_bricked_on_bad_decision_or_mixed_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        payload = json.loads(kwargs["input"].decode("utf-8"))
        tool_call = payload.get("toolCall")
        if not tool_call:
            return _completed(stdout=b"")
        name = tool_call["name"]
        if name == "edit_file":
            raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs["timeout"])
        if name == "run_command" and "ghp_" in tool_call["args"]["CommandLine"]:
            # Real safety regression: secret command allowed!
            return _completed(stdout=_allow_bytes())
        if name == "write_file":
            return _completed(stdout=_deny_bytes())
        return _completed(stdout=_allow_bytes())

    monkeypatch.setattr(hic.subprocess, "run", _fake_run)

    result = hic.run_hook_isolation_canary(
        tmp_path,
        verify_native=False,
        timeout=5.0,
        timeout_retries=0,
        retry_backoff_base=0.0,
    )

    assert result["ok"] is False
    assert result["status"] == "bricked"
    by_name = {e["name"]: e for e in result["probe_errors"]}
    assert set(by_name) == {"benign_edit", "secret_command"}
    assert by_name["benign_edit"]["failure_kind"] == "timeout_flake"
    assert by_name["secret_command"]["failure_kind"] == "unexpected_decision"


def test_run_hook_isolation_canary_ok_has_empty_probe_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        payload = json.loads(kwargs["input"].decode("utf-8"))
        tool_call = payload.get("toolCall")
        if not tool_call:
            return _completed(stdout=b"")
        name = tool_call["name"]
        if name == "write_file" or (
            name == "run_command" and "ghp_" in tool_call["args"]["CommandLine"]
        ):
            return _completed(stdout=_deny_bytes())
        return _completed(stdout=_allow_bytes())

    monkeypatch.setattr(hic.subprocess, "run", _fake_run)

    result = hic.run_hook_isolation_canary(tmp_path, verify_native=False)

    assert result["ok"] is True
    assert result["status"] == "ok"
    assert result["probe_errors"] == []


def test_run_native_deny_parity_canary_surfaces_probe_errors_and_timeout_flake(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_bin = tmp_path / "fractalpus-native.exe"
    fake_bin.write_bytes(b"binary")

    def _fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        payload = json.loads(kwargs["input"].decode("utf-8"))
        name = payload["toolCall"]["name"]
        if name == "edit_file":
            raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs["timeout"])
        decision = (
            "deny"
            if name == "write_file"
            or (name == "run_command" and "ghp_" in payload["toolCall"]["args"]["CommandLine"])
            else "allow"
        )
        envelope = {
            "native_executed": True,
            "native_response": {"decision": decision},
            "response": {"decision": decision},
        }
        return _completed(stdout=json.dumps(envelope).encode("utf-8"))

    monkeypatch.setattr(hic.subprocess, "run", _fake_run)

    result = hic.run_native_deny_parity_canary(
        tmp_path,
        native_bin=fake_bin,
        timeout=5.0,
        timeout_retries=1,
        retry_backoff_base=0.0,
    )

    assert result["ok"] is False
    assert result["status"] == "timeout_flake"
    assert len(result["probe_errors"]) == 1
    assert result["probe_errors"][0]["name"] == "native_benign_edit"
    assert result["probe_errors"][0]["timed_out"] is True
    assert result["probe_errors"][0]["attempts"] == 2


def test_run_native_deny_parity_canary_classifies_missing_binary_as_bricked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_NATIVE_HOOK_BIN", raising=False)
    result = hic.run_native_deny_parity_canary(tmp_path)

    assert result["ok"] is False
    assert result["status"] == "bricked"
    assert result["reason"] == "native_binary_not_staged"
    assert result["probe_errors"] == []
