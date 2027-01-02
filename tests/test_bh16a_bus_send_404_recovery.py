"""Tests for BH-16A (#9569): ConversationService/SendMessage HTTP 404 recovery & delivery_mode."""

from __future__ import annotations

import argparse
import io
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus import send as bus_send
from fractalpus.bus_cells import _cs_endpoint_store as ep_store
from fractalpus.bus_cells import cs_transport_cell as cs_cell
from scripts import org_bus


class _FakeResponse:
    def __init__(self, body: dict[str, Any]) -> None:
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _http_404(url: str, body: str = '{"error":"not found"}') -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url=url,
        code=404,
        msg="Not Found",
        hdrs=None,
        fp=io.BytesIO(body.encode("utf-8")),
    )


def _write_endpoint(ops_dir: Path, address: str, token: str) -> None:
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / ".cs_endpoint.json").write_text(
        json.dumps({"address": address, "token": token}),
        encoding="utf-8",
    )


def _make_send_args(
    *,
    to: str,
    kind: str,
    ops_dir: Path,
    message: str = "hello",
) -> argparse.Namespace:
    return argparse.Namespace(
        to=to,
        kind=kind,
        ops_dir=str(ops_dir),
        message=message,
        msg="",
        payload_json="",
        priority="",
        from_cid="11111111-1111-1111-1111-111111111111",
        from_slot="sniper",
        from_role="builder",
        correlation_id="",
        idempotency_key="",
        ttl_s=None,
        wave_complete=False,
    )


def test_call_cs_404_invalidates_cache_rediscovers_and_retries_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    inbox_dir = ops_dir / "inbox"
    cid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    stale_addr = "127.0.0.1:41001"
    fresh_addr = "127.0.0.1:41002"
    stale_tok = "tok-stale-001"
    fresh_tok = "tok-fresh-002"

    _write_endpoint(ops_dir, fresh_addr, fresh_tok)
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", stale_addr)
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", stale_tok)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    seen_calls: list[tuple[str, str]] = []
    cache_cleared = {"count": 0}
    orig_clear = ep_store.clear_published_endpoint_cache

    def _spy_clear() -> None:
        cache_cleared["count"] += 1
        orig_clear()

    monkeypatch.setattr(cs_cell, "clear_published_endpoint_cache", _spy_clear)

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 5.0) -> _FakeResponse:
        tok = req.headers.get("X-antigravity-csrf-token") or req.headers.get("x-antigravity-csrf-token") or ""
        seen_calls.append((req.full_url, tok))
        if len(seen_calls) == 1:
            raise _http_404(req.full_url)
        return _FakeResponse({"delivered": True})

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    receipt = cs_cell.send_conversation_message(
        cid,
        "ping",
        inbox_dir=inbox_dir,
        ops_dir=ops_dir,
        allow_file_inbox=True,
    )

    assert len(seen_calls) == 2
    assert stale_addr in seen_calls[0][0]
    assert seen_calls[0][1] == stale_tok
    assert fresh_addr in seen_calls[1][0]
    assert seen_calls[1][1] == fresh_tok
    assert cache_cleared["count"] == 1
    assert receipt["sent"] is True
    assert receipt["delivery_mode"] == "rpc_live"
    assert receipt["fallback_used"] is False
    assert receipt["http_status"] == 200


def test_persistent_404_with_file_inbox_writes_durable_sentinel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    inbox_dir = ops_dir / "inbox"
    cid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    addr = "127.0.0.1:42001"
    tok = "tok-same-001"

    _write_endpoint(ops_dir, addr, tok)
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", addr)
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", tok)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    def _always_404(req: urllib.request.Request, timeout: float = 5.0) -> _FakeResponse:
        raise _http_404(req.full_url)

    monkeypatch.setattr(urllib.request, "urlopen", _always_404)

    receipt = cs_cell.send_conversation_message(
        cid,
        "important-payload",
        inbox_dir=inbox_dir,
        ops_dir=ops_dir,
        allow_file_inbox=True,
    )

    assert receipt["sent"] is False
    assert receipt["queued"] is True
    assert receipt["fallback_used"] is True
    assert receipt["transport"] == "durable_inbox"
    assert receipt["delivery_mode"] == "durable_inbox_fallback"
    assert receipt["http_status"] == 404
    assert receipt["endpoint_refreshed"] is False
    assert Path(receipt["inbox_path"]).is_file()

    persisted = org_bus.read_durable_inbox(cid, inbox_dir=inbox_dir)
    assert len(persisted) == 1
    assert (persisted[0].get("message") or persisted[0].get("text")) == "important-payload"


def test_persistent_404_without_file_inbox_does_not_queue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    inbox_dir = ops_dir / "inbox"
    cid = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    addr = "127.0.0.1:43001"
    tok = "tok-same-002"

    _write_endpoint(ops_dir, addr, tok)
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", addr)
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", tok)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    def _always_404(req: urllib.request.Request, timeout: float = 5.0) -> _FakeResponse:
        raise _http_404(req.full_url)

    monkeypatch.setattr(urllib.request, "urlopen", _always_404)

    receipt = cs_cell.send_conversation_message(
        cid,
        "no-queue-payload",
        inbox_dir=inbox_dir,
        ops_dir=ops_dir,
        allow_file_inbox=False,
    )

    assert receipt["sent"] is False
    assert receipt["queued"] is False
    assert receipt["fallback_used"] is False
    assert receipt["transport"] == "rpc:SendMessage"
    assert receipt["delivery_mode"] == "failed_http_404"
    assert receipt["http_status"] == 404
    assert not inbox_dir.exists() or list(inbox_dir.iterdir()) == []


def test_call_cs_404_retries_only_once_when_refreshed_endpoint_also_404s(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    cid = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    stale_addr = "127.0.0.1:44001"
    fresh_addr = "127.0.0.1:44002"

    _write_endpoint(ops_dir, fresh_addr, "tok-fresh-004")
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", stale_addr)
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "tok-stale-004")
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    attempts = {"count": 0}

    def _always_404(req: urllib.request.Request, timeout: float = 5.0) -> _FakeResponse:
        attempts["count"] += 1
        raise _http_404(req.full_url)

    monkeypatch.setattr(urllib.request, "urlopen", _always_404)

    with pytest.raises(cs_cell.ConversationServiceError) as exc_info:
        cs_cell.call_cs(
            "SendMessage",
            {"conversationId": cid, "message": [{"text": "retry-once"}]},
            ops_dir=ops_dir,
        )

    assert attempts["count"] == 2
    assert exc_info.value.status_code == 404
    assert exc_info.value.endpoint_refreshed is True


def test_handle_send_propagates_delivery_mode_and_dlqs_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    from fractalpus.comms import router as comms_router

    # Case A: delivery_mode derived from delivery_receipt.transport
    monkeypatch.setattr(
        comms_router,
        "send_comms_message",
        lambda **kwargs: {
            "ok": True,
            "delivery_state": "delivered",
            "envelope_id": "env-001",
            "delivery_receipt": {
                "status": "queued",
                "transport": "durable_inbox",
            },
        },
    )
    rc_ok = bus_send._handle_send(
        _make_send_args(to="22222222-2222-2222-2222-222222222222", kind="status", ops_dir=ops_dir)
    )
    out_ok = json.loads(capsys.readouterr().out.strip())
    assert rc_ok == 0
    assert out_ok["delivery_mode"] == "durable_inbox_fallback"

    # Case B: failed send with HTTP 404 is not dropped and gets DLQ'd
    target_cid = "33333333-3333-3333-3333-333333333333"
    monkeypatch.setattr(
        comms_router,
        "send_comms_message",
        lambda **kwargs: {
            "ok": False,
            "delivery_state": "failed_http_404",
            "delivery_mode": "failed_http_404",
            "error": "HTTP 404",
        },
    )
    rc_fail = bus_send._handle_send(
        _make_send_args(to=target_cid, kind="status", ops_dir=ops_dir)
    )
    out_fail = json.loads(capsys.readouterr().out.strip())
    assert rc_fail == 1
    assert out_fail["delivery_mode"] == "failed_http_404"
    assert out_fail["dlq_enqueued"] is True
    assert out_fail["dlq_digest"]

    dlq_path = ops_dir / "bus" / "dlq.jsonl"
    assert dlq_path.is_file()
    dlq_entries = [
        json.loads(line)
        for line in dlq_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(dlq_entries) == 1
    assert dlq_entries[0]["digest"] == out_fail["dlq_digest"]
    assert dlq_entries[0]["error"] == "HTTP 404"
    assert dlq_entries[0]["envelope"]["to"] == target_cid
    assert dlq_entries[0]["envelope"]["kind"] == "status"
