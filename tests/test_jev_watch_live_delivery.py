from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

import sys

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import jev_watch  # noqa: E402


def _future_iso(hours: int = 1) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def _make_watch_spec(watch_id: str = "w-live-1", subscriber: str = "cid-sleeping-agent-1") -> jev_watch.WatchSpec:
    return jev_watch.WatchSpec(
        watch_id=watch_id,
        principal="owner-1",
        scope="mission-1",
        evidence_source="pr_checks",
        question_pack=[{"id": "q1", "prompt": "Is CI green?"}],
        model="jev-test-model",
        rubric_version="v1",
        expires_utc=_future_iso(),
        budget=jev_watch.WatchBudget(
            max_requests=5,
            max_input_units=5000,
            max_bytes=50000,
            max_elapsed_ms=10000,
            max_in_flight=2,
            max_retries=1,
        ),
        subscriber=subscriber,
        wake_predicate={"match": True},
        last_cursor=None,
        verify_order=False,
    )


def _make_event(event_id: str, revision: str, text: str) -> dict[str, Any]:
    return {
        "id": event_id,
        "scope": "mission-1",
        "evidence_source": "pr_checks",
        "evidence_ref": "pr/42",
        "evidence_revision": revision,
        "text": text,
    }


def _read_ledger(state_path: Path) -> list[dict[str, Any]]:
    ledger_path = state_path.parent / ".ops" / "routing_ledger.jsonl"
    if not ledger_path.exists():
        return []
    return [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_positive_live_wake_ack_and_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_path = tmp_path / "watch_state.json"
    dispatched: list[tuple[str, str]] = []

    def fake_send(cid: str, text: str, *, timeout: float = 5.0, inbox_dir: Any = None) -> dict[str, Any]:
        dispatched.append((cid, text))
        return {
            "conversation_id": cid,
            "sent": True,
            "transport": "org_bus",
            "message_id": "msg-live-001",
        }

    import org_bus

    monkeypatch.setattr(org_bus, "send_conversation_message", fake_send)

    svc = jev_watch.WatchService(state_path, wake_callback=jev_watch._make_org_bus_wake_callback())
    svc.register(_make_watch_spec())

    deliveries = svc.ingest_event(
        _make_event("ev-1", "rev-1", "all checks passed"),
        live=True,
        transport=lambda payload: {"answers": {"w-live-1__q1": {"value": True}}},
    )

    assert len(deliveries) == 1
    assert len(dispatched) == 1
    assert dispatched[0][0] == "cid-sleeping-agent-1"

    delivery_id = deliveries[0].delivery_id
    state_data = json.loads(state_path.read_text(encoding="utf-8"))
    rec_before_ack = state_data["deliveries"][delivery_id]
    assert rec_before_ack["acked"] is False
    assert rec_before_ack["wake_status"] == "dispatched"
    assert rec_before_ack["wake_dispatch_receipt"]["dispatch_id"] == "msg-live-001"
    assert rec_before_ack["wake_latency_ms"] is not None
    assert rec_before_ack["wake_latency_ms"] >= 0.0

    acked_rec = svc.ack_delivery(delivery_id, principal="owner-1")
    assert acked_rec["acked"] is True
    assert acked_rec["ack_latency_ms"] is not None
    assert acked_rec["ack_latency_ms"] >= 0.0

    t_matched = jev_watch._parse_utc(acked_rec["matched_at_utc"])
    t_dispatched = jev_watch._parse_utc(acked_rec["wake_dispatched_at_utc"])
    t_acked = jev_watch._parse_utc(acked_rec["acked_at_utc"])
    assert t_matched <= t_dispatched <= t_acked

    ledger = _read_ledger(state_path)
    assert [entry["event"] for entry in ledger] == ["wake_dispatch", "delivery_ack"]
    assert ledger[0]["wake_dispatch_receipt"]["dispatch_id"] == "msg-live-001"
    assert ledger[1]["acked"] is True


def test_controlled_negative_non_matching_event_no_wake(tmp_path: Path) -> None:
    state_path = tmp_path / "watch_state.json"
    calls: list[jev_watch.WakeDelivery] = []

    svc = jev_watch.WatchService(state_path, wake_callback=lambda d: calls.append(d))
    svc.register(_make_watch_spec())

    non_matching_event = _make_event("ev-neg-1", "rev-neg-1", "ci still pending")
    non_matching_event["evidence_source"] = "unrelated_source"
    deliveries = svc.ingest_event(
        non_matching_event,
        live=True,
        transport=lambda payload: {"answers": {"w-live-1__q1": {"value": False}}},
    )

    assert deliveries == []
    assert calls == []
    assert _read_ledger(state_path) == []


def test_mutation_wake_transport_exception_recorded_failed_unacked(tmp_path: Path) -> None:
    state_path = tmp_path / "watch_state.json"

    def failing_cb(delivery: jev_watch.WakeDelivery) -> dict[str, Any]:
        raise RuntimeError("org_bus endpoint down")

    svc = jev_watch.WatchService(state_path, wake_callback=failing_cb)
    svc.register(_make_watch_spec())

    with pytest.raises(RuntimeError, match="org_bus endpoint down"):
        svc.ingest_event(
            _make_event("ev-fail-1", "rev-fail-1", "ci green"),
            live=True,
            transport=lambda payload: {"answers": {"w-live-1__q1": {"value": True}}},
        )

    state_data = json.loads(state_path.read_text(encoding="utf-8"))
    assert len(state_data["deliveries"]) == 1
    rec = next(iter(state_data["deliveries"].values()))
    assert rec["acked"] is False
    assert rec["wake_status"] == "failed"
    assert "org_bus endpoint down" in rec["wake_error"]
    assert rec["wake_dispatch_receipt"]["status"] == "failed"

    ledger = _read_ledger(state_path)
    assert len(ledger) == 1
    assert ledger[0]["wake_status"] == "failed"
    assert ledger[0]["acked"] is False


def test_mutation_wake_transport_failure_receipt_recorded_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_path = tmp_path / "watch_state.json"

    def fake_send_fail(cid: str, text: str, *, timeout: float = 5.0, inbox_dir: Any = None) -> dict[str, Any]:
        return {"conversation_id": cid, "sent": False, "transport": "org_bus", "error": "timeout"}

    import org_bus

    monkeypatch.setattr(org_bus, "send_conversation_message", fake_send_fail)

    svc = jev_watch.WatchService(state_path, wake_callback=jev_watch._make_org_bus_wake_callback())
    svc.register(_make_watch_spec())

    deliveries = svc.ingest_event(
        _make_event("ev-fail-2", "rev-fail-2", "ci green"),
        live=True,
        transport=lambda payload: {"answers": {"w-live-1__q1": {"value": True}}},
    )

    assert len(deliveries) == 1
    rec = json.loads(state_path.read_text(encoding="utf-8"))["deliveries"][deliveries[0].delivery_id]
    assert rec["acked"] is False
    assert rec["wake_status"] == "failed"
    assert rec["wake_error"] == "timeout"


def test_cli_wake_transport_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_path = tmp_path / "cli_state.json"
    captured: list[dict[str, Any]] = []
    real_cls = jev_watch.WatchService

    class SpyWatchService(real_cls):
        def __init__(self, path: Any, *, wake_callback: Any = None, **kwargs: Any) -> None:
            captured.append({"path": path, "wake_callback": wake_callback})
            super().__init__(path, wake_callback=wake_callback, **kwargs)

    monkeypatch.setattr(jev_watch, "WatchService", SpyWatchService)

    event_json = json.dumps(_make_event("ev-cli-1", "rev-cli-1", "hello"))
    assert jev_watch.main(["--state", str(state_path), "ingest", "--event", event_json]) == 0
    assert captured[-1]["wake_callback"] is None

    assert jev_watch.main(["--state", str(state_path), "ingest", "--event", event_json, "--live"]) == 0
    assert callable(captured[-1]["wake_callback"])

    assert (
        jev_watch.main(
            ["--state", str(state_path), "ingest", "--event", event_json, "--live", "--wake-transport", "none"]
        )
        == 0
    )
    assert captured[-1]["wake_callback"] is None


def test_concurrent_ack_preserved_during_wake_callback(tmp_path: Path) -> None:
    """If another WatchService instance (e.g. CLI process) ACKs while wake_callback
    is in flight, persisting the wake receipt must reload/merge and preserve acked=True.
    """
    state_path = tmp_path / "watch_state.json"

    def acking_callback(delivery: jev_watch.WakeDelivery) -> dict[str, Any]:
        # Simulate a separate CLI process loading state and ACKing concurrently.
        other = jev_watch.WatchService(state_path)
        acked = other.ack_delivery(delivery.delivery_id, principal="owner-1")
        assert acked["acked"] is True
        return {
            "transport": "callback",
            "status": "dispatched",
            "dispatch_id": "msg-concurrent-001",
        }

    svc = jev_watch.WatchService(state_path, wake_callback=acking_callback)
    svc.register(_make_watch_spec())

    deliveries = svc.ingest_event(
        _make_event("ev-conc-1", "rev-conc-1", "all checks passed"),
        live=True,
        transport=lambda payload: {"answers": {"w-live-1__q1": {"value": True}}},
    )

    assert len(deliveries) == 1
    delivery_id = deliveries[0].delivery_id
    state_data = json.loads(state_path.read_text(encoding="utf-8"))
    rec = state_data["deliveries"][delivery_id]
    assert rec["acked"] is True
    assert rec["acked_at_utc"] is not None
    assert rec["ack_latency_ms"] is not None
    assert rec["wake_status"] == "dispatched"
    assert rec["wake_dispatch_receipt"]["dispatch_id"] == "msg-concurrent-001"
    assert rec["wake_dispatched_at_utc"] is not None
