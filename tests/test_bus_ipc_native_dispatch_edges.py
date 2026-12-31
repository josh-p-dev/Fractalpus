"""Behavioral edge tests for S0IpcClient and native_dispatch."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus import native_dispatch
from fractalpus.bus.native_dispatch import (
    BACKEND_PYTHON_FALLBACK,
    ENV_DISABLE_NATIVE,
    _python_send_fallback,
    _run_native_or_fallback,
    dispatch_directory,
    dispatch_rebind,
)
from fractalpus.bus.s0_ipc_client import DEFAULT_TIMEOUT_S, S0IpcClient


def _write_state(path: Path, payload: Any) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class TestS0IpcClientEdges:
    @pytest.mark.parametrize("bad_timeout", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_timeout_falls_back_to_default(
        self, tmp_path: Path, bad_timeout: float
    ) -> None:
        client = S0IpcClient(
            state_file=tmp_path / "s0_ipc_daemon.json",
            timeout_s=bad_timeout,
        )
        assert math.isfinite(client.timeout_s)
        assert client.timeout_s == DEFAULT_TIMEOUT_S

    def test_load_state_rejects_missing_file(self, tmp_path: Path) -> None:
        client = S0IpcClient(state_file=tmp_path / "does_not_exist.json")
        with pytest.raises(ConnectionError, match="state_file_missing"):
            client._load_state()

    def test_load_state_rejects_malformed_json(self, tmp_path: Path) -> None:
        state_file = tmp_path / "s0_ipc_daemon.json"
        state_file.write_text("{not valid json", encoding="utf-8")
        client = S0IpcClient(state_file=state_file)
        with pytest.raises(ConnectionError, match="state_file_invalid"):
            client._load_state()

    @pytest.mark.parametrize("payload", [["a", "b"], "hello", 42, None])
    def test_load_state_rejects_non_object_json(
        self, tmp_path: Path, payload: Any
    ) -> None:
        state_file = _write_state(tmp_path / "s0_ipc_daemon.json", payload)
        client = S0IpcClient(state_file=state_file)
        with pytest.raises(ConnectionError, match="expected_object"):
            client._load_state()

    @pytest.mark.parametrize(
        "payload",
        [
            {"endpoint": 123, "nonce": "abc"},
            {"endpoint": "pipe://x", "nonce": ["abc"]},
            {"endpoint": ["pipe://x"], "nonce": "abc"},
            {"endpoint": "pipe://x", "nonce": 999},
            {"endpoint": "", "nonce": "abc"},
            {"endpoint": "   ", "nonce": "abc"},
            {"endpoint": "pipe://x", "nonce": ""},
            {"endpoint": "pipe://x", "nonce": "   "},
        ],
    )
    def test_load_state_rejects_non_string_or_blank_fields(
        self, tmp_path: Path, payload: dict[str, Any]
    ) -> None:
        state_file = _write_state(tmp_path / "s0_ipc_daemon.json", payload)
        client = S0IpcClient(state_file=state_file)
        with pytest.raises(ConnectionError, match="state_file_invalid"):
            client._load_state()

    @pytest.mark.parametrize("bad_op", ["", "   "])
    def test_request_rejects_empty_or_whitespace_op(
        self, tmp_path: Path, bad_op: str
    ) -> None:
        client = S0IpcClient(state_file=tmp_path / "s0_ipc_daemon.json")
        with pytest.raises(ValueError):
            client.request(bad_op)

    @pytest.mark.parametrize("bad_params", [["a"], "text", 123])
    def test_request_rejects_non_dict_params(
        self, tmp_path: Path, bad_params: Any
    ) -> None:
        client = S0IpcClient(state_file=tmp_path / "s0_ipc_daemon.json")
        with pytest.raises(TypeError):
            client.request("ping", params=bad_params)

    def test_request_rejects_mismatched_response_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = S0IpcClient(state_file=tmp_path / "s0_ipc_daemon.json")
        client._nonce = "test-nonce"
        monkeypatch.setattr(client, "_connect_locked", lambda: None)
        monkeypatch.setattr(
            client,
            "_send_and_recv_locked",
            lambda _payload: json.dumps(
                {"id": "999", "ok": True, "data": {"ok": True}}
            ).encode("utf-8"),
        )
        with pytest.raises(ValueError, match="response_id_mismatch"):
            client.request("ping", {})

    def test_request_does_not_retry_on_timeout_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = S0IpcClient(state_file=tmp_path / "s0_ipc_daemon.json")
        client._nonce = "test-nonce"
        calls = 0

        def _timeout(_payload: bytes) -> bytes:
            nonlocal calls
            calls += 1
            raise TimeoutError("timed out")

        monkeypatch.setattr(client, "_connect_locked", lambda: None)
        monkeypatch.setattr(client, "_send_and_recv_locked", _timeout)
        with pytest.raises(TimeoutError):
            client.request("ping", {})
        assert calls == 1


class TestNativeDispatchEdges:
    @pytest.mark.parametrize(
        ("role_key", "new_cid"),
        [
            ("", "cid-2"),
            ("   ", "cid-2"),
            ("l1:core", ""),
            ("l1:core", "   "),
        ],
    )
    def test_dispatch_rebind_rejects_empty_role_key_or_new_cid(
        self, role_key: str, new_cid: str
    ) -> None:
        with pytest.raises(ValueError):
            dispatch_rebind(role_key=role_key, new_cid=new_cid)

    def test_dispatch_directory_rejects_invalid_action(self) -> None:
        with pytest.raises(ValueError):
            dispatch_directory(action="invalid")

    def test_dispatch_directory_resolve_rejects_empty_address(self) -> None:
        with pytest.raises(ValueError):
            dispatch_directory(action="resolve", address="")

    def test_run_native_or_fallback_disabled_by_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(ENV_DISABLE_NATIVE, "1")
        res = _run_native_or_fallback(
            op="status",
            native_args=["bus", "status", "--json"],
            validator=lambda _obj: None,
            fallback_fn=lambda: {"ok": True, "source": "py"},
        )
        assert res.ok is True
        assert res.backend == BACKEND_PYTHON_FALLBACK
        assert res.fallback_reason is not None
        assert ENV_DISABLE_NATIVE in res.fallback_reason
        assert res.data == {"ok": True, "source": "py"}

    @pytest.mark.parametrize("bad_timeout", [float("nan"), float("inf")])
    def test_run_native_or_fallback_non_finite_timeout_succeeds_safely(
        self, monkeypatch: pytest.MonkeyPatch, bad_timeout: float
    ) -> None:
        monkeypatch.delenv(ENV_DISABLE_NATIVE, raising=False)
        monkeypatch.setattr(
            native_dispatch,
            "resolve_native_bus_binary",
            lambda: (None, "missing"),
        )
        res = _run_native_or_fallback(
            op="status",
            native_args=["bus", "status", "--json"],
            validator=lambda _obj: None,
            fallback_fn=lambda: {"ok": True},
            timeout_s=bad_timeout,
        )
        assert res.ok is True
        assert res.backend == BACKEND_PYTHON_FALLBACK
        assert res.fallback_reason is not None

    def test_python_send_fallback_preserves_failure_reasons_in_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import fractalpus.comms.router as router_mod

        monkeypatch.setattr(
            router_mod,
            "send_comms_message",
            lambda **_kwargs: {
                "ok": False,
                "pushed_count": 0,
                "spooled_count": 0,
                "deliveries": [
                    {
                        "conversation_id": "cid-fail-1",
                        "state": "failed",
                        "error": "recipient_unreachable",
                    },
                    {
                        "recipient_key": "l2:worker",
                        "state": "failed",
                        "reason": "rpc_refused",
                    },
                ],
            },
        )
        out = _python_send_fallback(
            to="l2:worker",
            message="ping",
            sender_cid="l1:core",
            kind="PROGRESS",
            ops_dir=None,
            shifts_dirs=None,
        )
        assert out["ok"] is False
        assert out["failed_count"] == 2
        assert any("recipient_unreachable" in err for err in out["errors"])
        assert any("rpc_refused" in err for err in out["errors"])
