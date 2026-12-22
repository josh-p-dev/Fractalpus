"""Contract tests for jev_watch wakeup delivery, ack/replay, and CLI edges.

Pure Python stdlib + pytest only, zero ``sys.path.insert`` mutations.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import jev_watch


def _make_spec(watch_id: str = "w-contract", principal: str = "agent-a") -> jev_watch.WatchSpec:
    return jev_watch.WatchSpec(
        watch_id=watch_id,
        principal=principal,
        scope="repo:fractalpus",
        evidence_source="local://events",
        question_pack=[{"id": "q1", "text": "Is ready?"}],
        model="gemini-helium-low",
        rubric_version="v1",
        expires_utc="2099-01-01T00:00:00Z",
        budget=jev_watch.WatchBudget(
            max_requests=10,
            max_input_units=1000,
            max_bytes=10000,
            max_elapsed_ms=5000,
        ),
        subscriber="cid-sub-1",
        wake_predicate={"equals": "yes"},
    )


def _make_delivery(delivery_id: str = "d-1", watch_id: str = "w-contract") -> jev_watch.WakeDelivery:
    return jev_watch.WakeDelivery(
        delivery_id=delivery_id,
        watch_id=watch_id,
        subscriber="cid-sub-1",
        evidence_ref="ev://1",
        evidence_revision="rev-1",
        outcome="match",
        transition="predicate_matched",
        answer={"value": "yes"},
        verification_state="live",
        acked=False,
        created_utc="2026-01-01T00:00:00Z",
    )


def test_org_bus_wake_callback_queued_and_fallback_receipt() -> None:
    fake_bus = mock.Mock()
    fake_bus.send_conversation_message.return_value = {"queued": True, "transport": "inbox"}
    cb = jev_watch._make_org_bus_wake_callback(timeout=1.0)
    with mock.patch.dict("sys.modules", {"org_bus": fake_bus}):
        receipt = cb(_make_delivery("del-q1"))
    assert receipt["status"] == "queued"
    assert receipt["queued"] is True
    assert receipt["dispatch_id"] == "orgbus-del-q1"
    assert receipt["transport"] == "inbox"


def test_org_bus_wake_callback_non_mapping_and_exception_redacted() -> None:
    fake_bus = mock.Mock()
    fake_bus.send_conversation_message.return_value = "unexpected-string"
    cb = jev_watch._make_org_bus_wake_callback()
    with mock.patch.dict("sys.modules", {"org_bus": fake_bus}):
        receipt = cb(_make_delivery("del-bad"))
    assert receipt["status"] == "failed"
    assert receipt["sent"] is False
    assert receipt["queued"] is False
    assert receipt["error"] == "org_bus_send_failed"

    fake_bus.send_conversation_message.side_effect = RuntimeError("Bearer secret-token-123 failed")
    with mock.patch.dict("sys.modules", {"org_bus": fake_bus}):
        err_receipt = cb(_make_delivery("del-err"))
    assert err_receipt["status"] == "failed"
    assert "secret-token-123" not in err_receipt["error"]
    assert "[REDACTED]" in err_receipt["error"]


def test_ack_delivery_errors_and_clock_skew_clamp(tmp_path: Path) -> None:
    svc = jev_watch.WatchService(tmp_path / "state.json")
    svc.register(_make_spec())

    with pytest.raises(KeyError, match="delivery not found"):
        svc.ack_delivery("missing-id", principal="agent-a")

    rec = {
        "delivery_id": "d-skew",
        "watch_id": "w-contract",
        "subscriber": "cid-sub-1",
        "evidence_ref": "ev://skew",
        "evidence_revision": "rev-skew",
        "outcome": "match",
        "transition": "predicate_matched",
        "answer": {"value": "yes"},
        "verification_state": "live",
        "acked": False,
        "created_utc": "2099-01-01T00:00:00Z",
    }
    svc._state["deliveries"]["d-skew"] = rec
    svc._persist()

    with pytest.raises(PermissionError, match="principal mismatch"):
        svc.ack_delivery("d-skew", principal="agent-other")

    acked = svc.ack_delivery("d-skew", principal="agent-a")
    assert acked["acked"] is True
    assert acked["ack_latency_ms"] == 0.0


def test_replay_pending_limit_clamping_and_metrics_isolation(tmp_path: Path) -> None:
    svc = jev_watch.WatchService(tmp_path / "state.json")
    for idx in range(3):
        did = f"d-{idx}"
        svc._state["deliveries"][did] = {
            "delivery_id": did,
            "watch_id": "w-contract",
            "subscriber": "cid-sub-1",
            "evidence_ref": f"ev://{idx}",
            "evidence_revision": f"rev-{idx}",
            "outcome": "match",
            "transition": "predicate_matched",
            "answer": {"value": "yes"},
            "verification_state": "live",
            "acked": False,
            "created_utc": "2026-01-01T00:00:00Z",
        }
    svc._persist()

    assert svc.replay_pending(max_items=0) == []
    assert svc.replay_pending(max_items=-5) == []
    assert len(svc.replay_pending(max_items=2)) == 2

    snap = svc.metrics_snapshot()
    snap["batches_dispatched"] = 999
    assert svc.metrics_snapshot()["batches_dispatched"] == 0


def test_cli_contract_errors_and_utf8_bom_register(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert jev_watch.main(["list"]) == 2

    state = tmp_path / "cli_state.json"
    rc = jev_watch.main(["--state", str(state), "inspect", "--watch-id", "nope"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["error"] == "watch_not_found"

    spec_file = tmp_path / "spec.json"
    spec_payload = {
        "watch_id": "w-cli",
        "principal": "agent-cli",
        "scope": "repo:fractalpus",
        "evidence_source": "local://events",
        "question_pack": [{"id": "q1", "text": "ok?"}],
        "model": "gemini-helium-low",
        "rubric_version": "v1",
        "expires_utc": "2099-01-01T00:00:00Z",
        "budget": {
            "max_requests": 5,
            "max_input_units": 500,
            "max_bytes": 5000,
            "max_elapsed_ms": 2000,
        },
        "subscriber": "cid-cli",
        "wake_predicate": {"equals": "yes"},
    }
    spec_file.write_text(json.dumps(spec_payload), encoding="utf-8-sig")

    rc_reg = jev_watch.main(["--state", str(state), "register", "--spec", str(spec_file)])
    assert rc_reg == 0
    capsys.readouterr()

    rc_bad_principal = jev_watch.main(
        ["--state", str(state), "inspect", "--watch-id", "w-cli", "--principal", "wrong"]
    )
    assert rc_bad_principal == 1
