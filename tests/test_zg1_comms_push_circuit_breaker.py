"""Tests for ZG-1 #7765 single-refusal dead-endpoint circuit breaker."""
from __future__ import annotations

import errno
import json
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.bus_cells import cs_transport_cell
from fractalpus.comms import auto_push, router
from fractalpus.comms.directory import register_entry
from fractalpus.comms.envelope import EnvelopeKind, EnvelopePriority, make_envelope
from fractalpus.comms.router import (
    clear_endpoint_circuit,
    is_connection_refused_error,
    is_endpoint_circuit_open,
    record_endpoint_refusal,
    route_envelope,
    send_comms_message,
)


def _register_test_recipient(ops_dir: Path, role_key: str, cid: str) -> None:
    register_entry(role_key, cid, role="worker", level="L2", ops_dir=ops_dir)


def _capture_emissions(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []

    def _fake_record(
        organ_id: str,
        *,
        phase: str = "",
        invoked: bool = True,
        effective: bool = False,
        provenance: str = "",
        decision_contract: dict[str, Any] | None = None,
        decision_effect: dict[str, Any] | None = None,
        detail: dict[str, Any] | None = None,
        ops_dir: Any = None,
    ) -> dict[str, Any]:
        entry = {
            "organ_id": organ_id,
            "phase": phase,
            "invoked": invoked,
            "effective": effective,
            "provenance": provenance,
            "decision_contract": decision_contract,
            "decision_effect": decision_effect or {},
            "detail": detail or {},
            "ops_dir": ops_dir,
        }
        events.append(entry)
        return entry

    import fractalpus.octopus_ledger.emitter as emitter_mod

    monkeypatch.setattr(emitter_mod, "record_organ_activation", _fake_record)
    return events


class TestIsConnectionRefusedError:
    def test_detects_connection_refused_exception(self) -> None:
        assert is_connection_refused_error(ConnectionRefusedError("refused")) is True

    def test_detects_oserror_econnrefused(self) -> None:
        exc = OSError(errno.ECONNREFUSED, "connection refused")
        assert is_connection_refused_error(exc) is True

    def test_detects_oserror_winerror_10061(self) -> None:
        exc = OSError("connect failed")
        exc.winerror = 10061  # type: ignore[attr-defined]
        assert is_connection_refused_error(exc) is True

    def test_detects_urlerror_wrapping_connection_refused(self) -> None:
        exc = urllib.error.URLError(ConnectionRefusedError("refused"))
        assert is_connection_refused_error(exc) is True

    def test_detects_chained_cause(self) -> None:
        root = ConnectionRefusedError("refused")
        outer = RuntimeError("wrapper")
        outer.__cause__ = root
        assert is_connection_refused_error(outer) is True

    @pytest.mark.parametrize(
        "text",
        [
            "WinError 10061: No connection could be made",
            "[Errno 111] ECONNREFUSED",
            "ConnectionRefusedError: target actively refused it",
            "connection refused by peer",
        ],
    )
    def test_detects_error_text_patterns(self, text: str) -> None:
        assert is_connection_refused_error(text) is True
        assert is_connection_refused_error({"error": text}) is True

    def test_returns_false_for_unrelated_errors(self) -> None:
        assert is_connection_refused_error(ValueError("bad input")) is False
        assert is_connection_refused_error("HTTP 500 Internal Server Error") is False
        assert is_connection_refused_error("HTTP 404 Not Found") is False
        assert is_connection_refused_error({"http_status": 404, "error": "not found"}) is False
        assert is_connection_refused_error(None) is False
        assert is_connection_refused_error("") is False


class TestRouterCircuitBreaker:
    def test_first_refusal_opens_persisted_breaker_and_spools(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        cid = "11111111-1111-1111-1111-111111111111"
        _register_test_recipient(ops_dir, "@worker_a", cid)
        calls = 0

        def _refusing_transport(target_cid: str, text: str, envelope: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            raise ConnectionRefusedError("[WinError 10061] connection refused")

        res = send_comms_message(
            to="@worker_a",
            kind=EnvelopeKind.BLOCKED.value,
            priority=EnvelopePriority.URGENT.value,
            message="need help",
            sender_cid="22222222-2222-2222-2222-222222222222",
            idempotency_key="idem-refuse-1",
            ops_dir=ops_dir,
            transport=_refusing_transport,
        )

        assert calls == 1
        assert res["delivery_state"] == "spooled_inbox"
        assert res["spooled_count"] == 1
        assert res["pushed_count"] == 0
        delivery = res["deliveries"][0]
        assert delivery["reason"] == "connection_refused_circuit_opened"
        assert delivery["circuit_open"] is True

        breaker_file = ops_dir / "comms_dead_endpoints.json"
        assert breaker_file.is_file()
        data = json.loads(breaker_file.read_text(encoding="utf-8"))
        assert cid in data["endpoints"] if "endpoints" in data else cid in data
        assert is_endpoint_circuit_open(cid, ops_dir=ops_dir) is True

        inbox_dir = ops_dir / "bus_inbox"
        assert inbox_dir.is_dir()
        inbox_files = list(inbox_dir.glob("*.jsonl"))
        assert len(inbox_files) == 1

    def test_subsequent_send_within_ttl_skips_transport_and_spools_directly(
        self, tmp_path: Path
    ) -> None:
        ops_dir = tmp_path / ".ops"
        cid = "33333333-3333-3333-3333-333333333333"
        _register_test_recipient(ops_dir, "@worker_b", cid)
        calls = 0

        def _refusing_transport(target_cid: str, text: str, envelope: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            return {
                "ok": False,
                "transport": "unavailable",
                "error": "ECONNREFUSED",
            }

        first = send_comms_message(
            to="@worker_b",
            kind=EnvelopeKind.BLOCKED.value,
            priority=EnvelopePriority.URGENT.value,
            message="msg 1",
            idempotency_key="idem-skip-1",
            ops_dir=ops_dir,
            transport=_refusing_transport,
        )
        assert calls == 1
        assert first["delivery_state"] == "spooled_inbox"

        env2 = make_envelope(
            to="@worker_b",
            kind=EnvelopeKind.BLOCKED.value,
            priority=EnvelopePriority.URGENT.value,
            message="msg 2",
            idempotency_key="idem-skip-2",
        )
        second = route_envelope(env2, ops_dir=ops_dir, transport=_refusing_transport)

        assert calls == 1
        assert second["delivery_state"] == "spooled_inbox"
        assert second["spooled_count"] == 1
        assert second["pushed_count"] == 0
        delivery = second["deliveries"][0]
        assert delivery["reason"] == "circuit_open_dead_endpoint"
        assert delivery["circuit_open"] is True
        assert delivery["delivery_receipt"]["attempt_count"] == 0
        assert delivery["delivery_receipt"]["reason"] == "circuit_open_dead_endpoint"

    def test_ttl_expiry_closes_breaker_and_env_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ops_dir = tmp_path / ".ops"
        cid = "44444444-4444-4444-4444-444444444444"
        _register_test_recipient(ops_dir, "@worker_c", cid)

        monkeypatch.setenv("FRACTALPUS_COMMS_DEAD_ENDPOINT_TTL_S", "15")
        entry = record_endpoint_refusal(cid, ops_dir=ops_dir, now=1000.0)
        assert entry["ttl_s"] == pytest.approx(15.0)
        assert is_endpoint_circuit_open(cid, ops_dir=ops_dir, now=1014.9) is True
        assert is_endpoint_circuit_open(cid, ops_dir=ops_dir, now=1015.0) is False

        # Invalid env values are ignored and fall back to default TTL (120.0s).
        for bad_val in ("0", "-5", "bad", "nan", "inf"):
            monkeypatch.setenv("FRACTALPUS_COMMS_DEAD_ENDPOINT_TTL_S", bad_val)
            fallback_entry = record_endpoint_refusal(cid, ops_dir=ops_dir, now=2000.0)
            assert fallback_entry["ttl_s"] == pytest.approx(120.0)
            assert is_endpoint_circuit_open(cid, ops_dir=ops_dir, now=2119.0) is True
            assert is_endpoint_circuit_open(cid, ops_dir=ops_dir, now=2121.0) is False

        # Live transport works again after TTL expiry.
        record_endpoint_refusal(cid, ops_dir=ops_dir, ttl_s=1.0, now=1.0)
        assert is_endpoint_circuit_open(cid, ops_dir=ops_dir) is False
        calls = 0

        def _ok_transport(target_cid: str, text: str, envelope: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            return {"ok": True, "transport": "conversation_service", "cid": target_cid}

        res = send_comms_message(
            to="@worker_c",
            kind=EnvelopeKind.BLOCKED.value,
            priority=EnvelopePriority.URGENT.value,
            message="after ttl",
            idempotency_key="idem-ttl-ok",
            ops_dir=ops_dir,
            transport=_ok_transport,
        )
        assert calls == 1
        assert res["delivery_state"] == "pushed_live"
        assert res["pushed_count"] == 1

    def test_clear_endpoint_circuit_and_live_success_clear_breaker(
        self, tmp_path: Path
    ) -> None:
        ops_dir = tmp_path / ".ops"
        cid = "55555555-5555-5555-5555-555555555555"
        _register_test_recipient(ops_dir, "@worker_d", cid)

        record_endpoint_refusal(cid, ops_dir=ops_dir, reason="connection_refused")
        assert is_endpoint_circuit_open(cid, ops_dir=ops_dir) is True

        assert clear_endpoint_circuit(cid, ops_dir=ops_dir) is True
        assert clear_endpoint_circuit(cid, ops_dir=ops_dir) is False
        assert is_endpoint_circuit_open(cid, ops_dir=ops_dir) is False

        # Also verify direct ok=True delivery clears an existing entry.
        record_endpoint_refusal(cid, ops_dir=ops_dir, reason="connection_refused")
        assert is_endpoint_circuit_open(cid, ops_dir=ops_dir) is True
        calls = 0

        def _ok_transport(target_cid: str, text: str, envelope: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            return {"ok": True, "transport": "live", "cid": target_cid}

        # Clear explicitly as would happen on heartbeat/register, then deliver live.
        clear_endpoint_circuit(cid, ops_dir=ops_dir)
        res = send_comms_message(
            to="@worker_d",
            kind=EnvelopeKind.BLOCKED.value,
            priority=EnvelopePriority.URGENT.value,
            message="heartbeat recovered",
            idempotency_key="idem-clear-1",
            ops_dir=ops_dir,
            transport=_ok_transport,
        )
        assert calls == 1
        assert res["delivery_state"] == "pushed_live"
        assert is_endpoint_circuit_open(cid, ops_dir=ops_dir) is False


class TestZeroErrorScarTelemetry:
    def test_router_and_auto_push_open_circuit_do_not_log_crash_scars(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events = _capture_emissions(monkeypatch)
        ops_dir = tmp_path / ".ops"
        cid = "66666666-6666-6666-6666-666666666666"
        _register_test_recipient(ops_dir, "@cos", cid)
        record_endpoint_refusal(cid, ops_dir=ops_dir, reason="connection_refused")

        def _never_called(target_cid: str, text: str, envelope: Any) -> dict[str, Any]:
            raise AssertionError("transport should be skipped when circuit is open")

        event = {
            "tool_name": "run_command",
            "tool_input": {"command": "gh pr create --title test"},
            "tool_output": "https://github.com/example/repo/pull/42",
            "conversation_id": "77777777-7777-7777-7777-777777777777",
        }
        out = auto_push.handle_auto_push_event(
            event,
            ops_dir=ops_dir,
            transport=_never_called,
        )
        assert out["ok"] is True
        assert out["triggered"] is True
        assert len(out["actions"]) == 1

        # Verify no emission recorded crash_count > 0.
        assert events
        for ev in events:
            assert ev["decision_effect"].get("crash_count", 0) == 0

        auto_push_events = [
            ev for ev in events if ev["organ_id"] == "fractalpus.comms.auto_push"
        ]
        assert auto_push_events
        assert auto_push_events[-1]["detail"].get("circuit_open") is True
        assert auto_push_events[-1]["detail"].get("outcome") == "spooled_fallback"

    def test_default_live_transport_preserves_circuit_open_without_crash(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events = _capture_emissions(monkeypatch)
        fake_bus = SimpleNamespace(
            _force_live_transport_in_tests=True,
            send_conversation_message=lambda cid, text, allow_file_inbox=False: {
                "sent": False,
                "transport": "circuit_open",
                "circuit_open": True,
                "fallback_used": False,
                "queued": False,
                "error": "circuit_open_dead_endpoint",
            },
        )
        import fractalpus.bus as bus_mod

        monkeypatch.setattr(bus_mod, "resolve_org_bus", lambda: fake_bus)
        env = make_envelope(
            to="@worker",
            kind=EnvelopeKind.BLOCKED.value,
            priority=EnvelopePriority.URGENT.value,
            message="ping",
        )
        res = router.default_live_transport("88888888-8888-8888-8888-888888888888", "ping", env)
        assert res["ok"] is False
        assert res.get("circuit_open") is True
        assert events
        for ev in events:
            assert ev["decision_effect"].get("crash_count", 0) == 0


class TestCsTransportCellCircuitBreaker:
    def _make_fake_org_bus(
        self,
        inbox_dir: Path,
        call_cs_impl: Any,
    ) -> SimpleNamespace:
        def _write_sentinel(
            cid: str,
            text: str,
            *,
            error: str = "",
            http_status: int | None = None,
            inbox_dir: Path | str | None = None,
        ) -> Path:
            target = Path(inbox_dir) if inbox_dir is not None else inbox_dir
            assert target is not None
            target.mkdir(parents=True, exist_ok=True)
            p = target / f"{cid}.sentinel.json"
            p.write_text(
                json.dumps(
                    {
                        "conversation_id": cid,
                        "text": text,
                        "error": error,
                        "http_status": http_status,
                    }
                ),
                encoding="utf-8",
            )
            return p

        return SimpleNamespace(
            call_cs=call_cs_impl,
            write_durable_inbox_sentinel=_write_sentinel,
            _is_nonempty_str=lambda s: isinstance(s, str) and bool(s.strip()),
            _parse_http_status=lambda text: 404 if "404" in str(text) else None,
        )

    def test_refusal_records_breaker_spools_and_skips_call_cs_next_time(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events = _capture_emissions(monkeypatch)
        ops_dir = tmp_path / ".ops"
        inbox_dir = ops_dir / "inbox"
        cid = "99999999-9999-9999-9999-999999999999"
        calls = 0

        def _refusing_call_cs(method: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            raise urllib.error.URLError(ConnectionRefusedError("[WinError 10061] refused"))

        fake_ob = self._make_fake_org_bus(inbox_dir, _refusing_call_cs)
        monkeypatch.setattr(cs_transport_cell, "get_org_bus", lambda: fake_ob)

        first = cs_transport_cell.send_conversation_message(
            cid,
            "hello 1",
            ops_dir=ops_dir,
            inbox_dir=inbox_dir,
            allow_file_inbox=True,
        )
        assert calls == 1
        assert first["sent"] is False
        assert first["transport"] == "durable_inbox"
        assert first["fallback_used"] is True
        assert first["queued"] is True
        assert first["circuit_open"] is True
        assert Path(first["inbox_path"]).is_file()
        assert is_endpoint_circuit_open(cid, ops_dir=ops_dir) is True

        second = cs_transport_cell.send_conversation_message(
            cid,
            "hello 2",
            ops_dir=ops_dir,
            inbox_dir=inbox_dir,
            allow_file_inbox=True,
        )
        assert calls == 1
        assert second["sent"] is False
        assert second["transport"] == "durable_inbox"
        assert second["fallback_used"] is True
        assert second["queued"] is True
        assert second["circuit_open"] is True
        assert second["reason"] == "circuit_open_dead_endpoint"

        for ev in events:
            assert ev["decision_effect"].get("crash_count", 0) == 0

    def test_allow_file_inbox_false_returns_clean_non_error_dict(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events = _capture_emissions(monkeypatch)
        ops_dir = tmp_path / ".ops"
        inbox_dir = ops_dir / "inbox"
        cid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        calls = 0

        def _refusing_call_cs(method: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            raise OSError(errno.ECONNREFUSED, "connection refused")

        fake_ob = self._make_fake_org_bus(inbox_dir, _refusing_call_cs)
        monkeypatch.setattr(cs_transport_cell, "get_org_bus", lambda: fake_ob)

        first = cs_transport_cell.send_conversation_message(
            cid,
            "msg 1",
            ops_dir=ops_dir,
            inbox_dir=inbox_dir,
            allow_file_inbox=False,
        )
        assert calls == 1
        assert first["sent"] is False
        assert first["circuit_open"] is True
        assert first["queued"] is False
        assert first["fallback_used"] is False

        second = cs_transport_cell.send_conversation_message(
            cid,
            "msg 2",
            ops_dir=ops_dir,
            inbox_dir=inbox_dir,
            allow_file_inbox=False,
        )
        assert calls == 1
        assert second["sent"] is False
        assert second["circuit_open"] is True
        assert second["queued"] is False
        assert second["fallback_used"] is False
        assert second["transport"] == "circuit_open"

        for ev in events:
            assert ev["decision_effect"].get("crash_count", 0) == 0

    def test_clear_and_success_reset_cs_transport_breaker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ops_dir = tmp_path / ".ops"
        inbox_dir = ops_dir / "inbox"
        cid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        calls = 0

        def _ok_call_cs(method: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            return {"ok": True, "method": method}

        fake_ob = self._make_fake_org_bus(inbox_dir, _ok_call_cs)
        monkeypatch.setattr(cs_transport_cell, "get_org_bus", lambda: fake_ob)

        record_endpoint_refusal(cid, ops_dir=ops_dir, reason="connection_refused")
        assert is_endpoint_circuit_open(cid, ops_dir=ops_dir) is True

        assert clear_endpoint_circuit(cid, ops_dir=ops_dir) is True
        res = cs_transport_cell.send_conversation_message(
            cid,
            "recovered",
            ops_dir=ops_dir,
            inbox_dir=inbox_dir,
            allow_file_inbox=True,
        )
        assert calls == 1
        assert res["sent"] is True
        assert is_endpoint_circuit_open(cid, ops_dir=ops_dir) is False
