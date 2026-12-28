"""Behavioral wiring tests for all 8 modified fractalpus.bus_cells modules.

Covers DecisionContractV1 / DecisionEffectV1 ledger emission, paired
invoked + effective semantics (execution_id, provenance == "live_execution",
decision_effect_state == "EFFECTIVE", operational_credit == 1.0), invoked-only
paths (operational_credit == 0.0), removal of the 8-file VoI scout cap, and
fail-open resilience when the ledger emitter raises.
"""

from __future__ import annotations

import argparse
from email.message import Message
import io
import json
from pathlib import Path
import sys
from typing import Any
import urllib.error

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import org_bus  # noqa: E402
from fractalpus.bus_cells import (  # noqa: E402
    _shared,
    blackboard_cell,
    budget_circuit_cell,
    cs_transport_cell,
    done_cmd_cell,
    done_honesty_cell,
    durable_inbox_cell,
    glob_reservation_cell,
    manifest_launch_cell,
)
from fractalpus.octopus_ledger import emitter as ledger_emitter  # noqa: E402
from fractalpus.octopus_ledger.emitter import read_ledger_events  # noqa: E402


@pytest.fixture(autouse=True)
def _bind_org_bus_module():
    prev = _shared.get_org_bus()
    _shared.set_org_bus_module(org_bus)
    try:
        yield
    finally:
        _shared.set_org_bus_module(prev)


@pytest.fixture
def ops_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ops = tmp_path / "ops"
    ops.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops))
    return ops


def _events_for(ops_dir: Path, organ_id: str, action: str) -> list[dict[str, Any]]:
    return [
        ev
        for ev in read_ledger_events(ops_dir=ops_dir)
        if ev.get("organ_id") == organ_id
        and isinstance(ev.get("detail"), dict)
        and ev["detail"].get("action") == action
    ]


def _assert_paired_effective(
    events: list[dict[str, Any]],
    *,
    organ_id: str,
    action: str,
    expected_count: int | None = None,
) -> None:
    invoked = [e for e in events if e.get("event_type") == "invoked"]
    effective = [e for e in events if e.get("event_type") == "effective"]
    assert invoked, f"expected invoked event for {organ_id}:{action}, got {events}"
    assert effective, f"expected effective event for {organ_id}:{action}, got {events}"
    if expected_count is not None:
        assert len(invoked) == expected_count, (
            f"expected {expected_count} invoked events for {organ_id}:{action}, got {len(invoked)}"
        )
        assert len(effective) == expected_count, (
            f"expected {expected_count} effective events for {organ_id}:{action}, got {len(effective)}"
        )
    inv_by_exec = {str(e.get("execution_id") or ""): e for e in invoked if e.get("execution_id")}
    matched = 0
    for eff in effective:
        exec_id = str(eff.get("execution_id") or "")
        assert exec_id, f"missing execution_id on effective event for {organ_id}:{action}: {eff}"
        assert exec_id in inv_by_exec, (
            f"effective event {exec_id} has no matching invoked event for {organ_id}:{action}"
        )
        assert eff.get("provenance") == "live_execution"
        assert inv_by_exec[exec_id].get("provenance") == "live_execution"
        detail = eff.get("detail") or {}
        assert detail.get("decision_effect_state") == "EFFECTIVE"
        assert detail.get("operational_credit") == 1.0
        matched += 1
    assert matched >= 1


def _assert_invoked_only(
    events: list[dict[str, Any]],
    *,
    organ_id: str,
    action: str,
) -> None:
    invoked = [e for e in events if e.get("event_type") == "invoked"]
    effective = [e for e in events if e.get("event_type") == "effective"]
    assert invoked, f"expected invoked event for {organ_id}:{action}, got {events}"
    assert not effective, f"expected NO effective event for {organ_id}:{action}, got {effective}"
    for inv in invoked:
        assert inv.get("provenance") == "live_execution"
        detail = inv.get("detail") or {}
        assert detail.get("operational_credit") == 0.0


class _FakeHTTPResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def _make_done_args(tmp_path: Path, **overrides: Any) -> argparse.Namespace:
    defaults: dict[str, Any] = {
        "slot": "mg01_slot",
        "file": "",
        "out": str(tmp_path / "DONE.json"),
        "cid": "cid-mg01-001",
        "deliverable": str(tmp_path / "deliverable.md"),
        "status": "completed",
        "verify_cmd": "pytest -q",
        "verify_exit_code": 0,
        "tests_passed": 3,
        "tests_failed": 0,
        "expected_deliverable": [],
        "no_change_justified": False,
        "no_change_rationale": "",
        "gh_issue_updated": True,
        "pr_url": "",
        "commit_sha": "",
        "repo_root": str(tmp_path),
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


# ---------------------------------------------------------------------------
# 1. blackboard_cell.py
# ---------------------------------------------------------------------------


def test_blackboard_cell_wiring(ops_dir: Path, tmp_path: Path) -> None:
    organ = "fractalpus.bus_cells.blackboard_cell"
    rollups_dir = ops_dir / "memory_rollups"

    posted = blackboard_cell.blackboard_post(
        scope="mg01",
        kind="note",
        message="wiring check message",
        ops_dir=str(ops_dir),
        blackboard_dir=str(ops_dir / "blackboard"),
        use_stigmergic=False,
    )
    assert isinstance(posted, dict)
    _assert_paired_effective(
        _events_for(ops_dir, organ, "blackboard_post"),
        organ_id=organ,
        action="blackboard_post",
    )

    rollup = blackboard_cell.emit_shift_memory_rollup(
        "mg01_scope",
        {"summary": "alpha wiring episode", "ts_utc": "2026-12-27T00:00:00Z"},
        base_dir=rollups_dir,
    )
    assert rollup.get("available") is True
    _assert_paired_effective(
        _events_for(ops_dir, organ, "emit_shift_memory_rollup"),
        organ_id=organ,
        action="emit_shift_memory_rollup",
    )

    recalled = blackboard_cell.recall_shift_memory(
        "mg01_scope",
        "alpha wiring",
        base_dir=rollups_dir,
    )
    assert len(recalled) >= 1
    _assert_paired_effective(
        _events_for(ops_dir, organ, "recall_shift_memory"),
        organ_id=organ,
        action="recall_shift_memory",
    )

    # Empty recall path emits invoked-only on a fresh ops dir.
    empty_ops = tmp_path / "ops_empty_recall"
    empty_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(empty_ops))
        empty_recall = blackboard_cell.recall_shift_memory(
            "nonexistent_scope_mg01",
            "zzznomatch",
            base_dir=empty_ops / "memory_rollups",
        )
    assert empty_recall == []
    _assert_invoked_only(
        _events_for(empty_ops, organ, "recall_shift_memory"),
        organ_id=organ,
        action="recall_shift_memory",
    )

    queue_path = tmp_path / "blind_excerpt_queue.json"
    packet = blackboard_cell.export_blind_excerpt_packet(
        "sanitized excerpt payload for review",
        queue_path=queue_path,
        review_id="rev-mg01",
    )
    assert isinstance(packet, dict)
    assert packet.get("available") is not False
    assert queue_path.is_file()
    _assert_paired_effective(
        _events_for(ops_dir, organ, "export_blind_excerpt_packet"),
        organ_id=organ,
        action="export_blind_excerpt_packet",
    )


# ---------------------------------------------------------------------------
# 2. budget_circuit_cell.py
# ---------------------------------------------------------------------------


def test_budget_circuit_cell_wiring(
    ops_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    organ = "fractalpus.bus_cells.budget_circuit_cell"
    monkeypatch.setattr(
        budget_circuit_cell.config_loader,
        "resolve_github",
        lambda cwd=None: {"repo": "org/fractalpus-test", "enforce_issue_binding": True},
    )

    budget_circuit_cell._enforce_gh_issue_binding(
        slot="l1_slot",
        level="l1",
        epic_issue="10",
        ticket_issue="11",
    )
    budget_circuit_cell._enforce_gh_issue_binding(
        slot="l2_slot",
        level="l2",
        epic_issue="10",
        ticket_issue="12",
    )
    budget_circuit_cell._enforce_gh_issue_binding(
        slot="l3_slot",
        level="l3",
        epic_issue="",
        ticket_issue="",
        parent_issue="12",
    )
    _assert_paired_effective(
        _events_for(ops_dir, organ, "enforce_gh_issue_binding"),
        organ_id=organ,
        action="enforce_gh_issue_binding",
        expected_count=3,
    )

    peer_swarms = [
        {
            "name": "peer-alpha",
            "owner_label": "owner:peer-alpha",
            "min_ready_feature_tickets": 2,
        }
    ]
    open_issues = [
        {"number": 101, "title": "Feature A", "labels": [{"name": "owner:peer-alpha"}, {"name": "type:feature"}]},
        {"number": 102, "title": "Feature B", "labels": [{"name": "owner:peer-alpha"}, {"name": "type:feature"}]},
        {"number": 200, "title": "Local work", "labels": [{"name": "type:feature"}]},
    ]
    budget_circuit_cell.check_peer_swarm_fairness_from_issues(
        slot="local_l1",
        level="l1",
        ticket_issue="200",
        peer_swarms=peer_swarms,
        open_issues=open_issues,
    )
    _assert_paired_effective(
        _events_for(ops_dir, organ, "check_peer_swarm_fairness_from_issues"),
        organ_id=organ,
        action="check_peer_swarm_fairness_from_issues",
    )

    ledger = budget_circuit_cell.BudgetLedger(tmp_path / "budget.db", default_cap_usd=50.0)
    try:
        active_1, handle_1 = budget_circuit_cell.budget_reserve_launch(
            "agent-commit",
            scope_key="mg01",
            estimated_usd=0.10,
            ledger=ledger,
        )
        assert active_1 is ledger
        assert handle_1 is not None
        commit_rx = budget_circuit_cell.budget_finalize_launch(
            ledger,
            handle_1,
            ok=True,
            actual_usd=0.04,
        )
        assert commit_rx is not None and commit_rx["action"] == "commit"

        active_2, handle_2 = budget_circuit_cell.budget_reserve_launch(
            "agent-rollback",
            scope_key="mg01",
            estimated_usd=0.10,
            ledger=ledger,
        )
        assert active_2 is ledger
        assert handle_2 is not None
        rb_rx = budget_circuit_cell.budget_finalize_launch(
            ledger,
            handle_2,
            ok=False,
            reason="unit_rollback_check",
        )
        assert rb_rx is not None and rb_rx["action"] == "rollback"
        assert rb_rx["rolled_back"] is True
    finally:
        ledger.close()

    _assert_paired_effective(
        _events_for(ops_dir, organ, "budget_reserve_launch"),
        organ_id=organ,
        action="budget_reserve_launch",
        expected_count=2,
    )
    _assert_paired_effective(
        _events_for(ops_dir, organ, "budget_finalize_launch"),
        organ_id=organ,
        action="budget_finalize_launch",
        expected_count=2,
    )


# ---------------------------------------------------------------------------
# 3. cs_transport_cell.py
# ---------------------------------------------------------------------------


def test_cs_transport_cell_wiring(
    ops_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    organ = "fractalpus.bus_cells.cs_transport_cell"
    bp_state = cs_transport_cell.record_cs_backpressure(
        status_code=429,
        retry_after_s=5.0,
        ops_dir=ops_dir,
    )
    assert bp_state["status_code"] == 429
    assert (ops_dir / "cs_backpressure.json").is_file()
    _assert_paired_effective(
        _events_for(ops_dir, organ, "record_cs_backpressure"),
        organ_id=organ,
        action="record_cs_backpressure",
    )

    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:9")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "test-csrf-token")
    budget_circuit_cell.reset_cs_circuit_registry()
    try:
        # 200 OK path
        monkeypatch.setattr(
            cs_transport_cell.urllib.request,
            "urlopen",
            lambda req, timeout=30.0: _FakeHTTPResponse(b'{"ok": true}'),
        )
        ok_resp = cs_transport_cell.call_cs("Ping", {"hello": "world"})
        assert ok_resp == {"ok": True}
        ping_events = _events_for(ops_dir, organ, "call_cs")
        _assert_invoked_only(ping_events, organ_id=organ, action="call_cs")
        assert any(
            isinstance(ev.get("detail"), dict)
            and ev["detail"].get("method") == "Ping"
            and ev["detail"].get("plumbing") is True
            and ev["detail"].get("operational_credit") == 0.0
            and ev["detail"].get("decision_effect_state") == "INVOKED"
            and "plumbing_receipt_cannot_earn_credit" in (ev["detail"].get("gate_failures") or [])
            for ev in ping_events
        ), f"expected Ping plumbing invoked-only event, got {ping_events}"

        # 500 error path (isolated ops dir for clean invoked-only check)
        err_ops = tmp_path / "ops_cs_500"
        err_ops.mkdir(parents=True, exist_ok=True)

        def _raise_500(req: Any, timeout: float = 30.0) -> Any:
            raise urllib.error.HTTPError(
                url="http://127.0.0.1:9/product.v1.ConversationService/Ping",
                code=500,
                msg="Internal Server Error",
                hdrs=Message(),
                fp=io.BytesIO(b"server boom"),
            )

        monkeypatch.setattr(cs_transport_cell.urllib.request, "urlopen", _raise_500)
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("FRACTALPUS_OPS_DIR", str(err_ops))
            with pytest.raises(cs_transport_cell.ConversationServiceError) as exc_info:
                cs_transport_cell.call_cs("Ping", {})
        assert exc_info.value.status_code == 500
        _assert_invoked_only(
            _events_for(err_ops, organ, "call_cs"),
            organ_id=organ,
            action="call_cs",
        )

        # send_conversation_message: 404 -> durable inbox fallback (effective=True)
        def _raise_404(method: str, payload: dict[str, Any], timeout: float = 5.0) -> Any:
            raise cs_transport_cell.ConversationServiceError(
                "ConversationService/SendMessage HTTP 404: missing",
                status_code=404,
                method=method,
            )

        monkeypatch.setattr(org_bus, "call_cs", _raise_404)
        fb_ops = tmp_path / "ops_msg_fb"
        fb_ops.mkdir(parents=True, exist_ok=True)
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("FRACTALPUS_OPS_DIR", str(fb_ops))
            fb_res = cs_transport_cell.send_conversation_message(
                "11111111-1111-4111-8111-111111111111",
                "queued hello",
                inbox_dir=tmp_path / "inbox_fb",
                allow_file_inbox=True,
            )
        assert fb_res["queued"] is True
        assert fb_res["transport"] == "durable_inbox"
        assert Path(fb_res["inbox_path"]).is_file()
        _assert_paired_effective(
            _events_for(fb_ops, organ, "send_conversation_message"),
            organ_id=organ,
            action="send_conversation_message",
        )

        # send_conversation_message: 404 with allow_file_inbox=False (invoked-only)
        nofb_ops = tmp_path / "ops_msg_nofb"
        nofb_ops.mkdir(parents=True, exist_ok=True)
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("FRACTALPUS_OPS_DIR", str(nofb_ops))
            nofb_res = cs_transport_cell.send_conversation_message(
                "11111111-1111-4111-8111-111111111111",
                "no inbox hello",
                inbox_dir=tmp_path / "inbox_nofb",
                allow_file_inbox=False,
            )
        assert nofb_res["queued"] is False
        assert nofb_res["sent"] is False
        assert nofb_res["http_status"] == 404
        _assert_invoked_only(
            _events_for(nofb_ops, organ, "send_conversation_message"),
            organ_id=organ,
            action="send_conversation_message",
        )
    finally:
        budget_circuit_cell.reset_cs_circuit_registry()


# ---------------------------------------------------------------------------
# 4. done_cmd_cell.py
# ---------------------------------------------------------------------------


def test_done_cmd_cell_wiring(
    ops_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    organ = "fractalpus.bus_cells.done_cmd_cell"
    monkeypatch.setattr(
        org_bus.config_loader,
        "resolve_jev_config",
        lambda cwd=None: {"live_hooks": {"done_audit": False}},
    )

    deliv = tmp_path / "deliverable.md"
    deliv.write_text("pytest -q\n3 passed\nexit code 0\n", encoding="utf-8")
    done_path = tmp_path / "DONE.json"

    rc_ok = done_cmd_cell.cmd_done(
        _make_done_args(tmp_path, out=str(done_path), deliverable=str(deliv))
    )
    assert rc_ok == 0
    assert done_path.is_file()
    _assert_paired_effective(
        _events_for(ops_dir, organ, "cmd_done"),
        organ_id=organ,
        action="cmd_done",
    )

    # Coincident output and deliverable path -> invoked only
    coin_ops = tmp_path / "ops_done_coin"
    coin_ops.mkdir(parents=True, exist_ok=True)
    coin_path = tmp_path / "same.json"
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(coin_ops))
        rc_coin = done_cmd_cell.cmd_done(
            _make_done_args(tmp_path, out=str(coin_path), deliverable=str(coin_path))
        )
    assert rc_coin == 1
    _assert_invoked_only(
        _events_for(coin_ops, organ, "cmd_done"),
        organ_id=organ,
        action="cmd_done",
    )

    # cmd_validate valid path
    val_ok_ops = tmp_path / "ops_val_ok"
    val_ok_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(val_ok_ops))
        rc_val_ok = done_cmd_cell.cmd_validate(
            argparse.Namespace(kind="done", file=str(done_path), strict=False)
        )
    assert rc_val_ok == 0
    _assert_paired_effective(
        _events_for(val_ok_ops, organ, "cmd_validate"),
        organ_id=organ,
        action="cmd_validate",
    )

    # cmd_validate invalid path -> invoked only
    bad_done = tmp_path / "BAD_DONE.json"
    bad_done.write_text("{}", encoding="utf-8")
    val_bad_ops = tmp_path / "ops_val_bad"
    val_bad_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(val_bad_ops))
        rc_val_bad = done_cmd_cell.cmd_validate(
            argparse.Namespace(kind="done", file=str(bad_done), strict=False)
        )
    assert rc_val_bad == 1
    _assert_invoked_only(
        _events_for(val_bad_ops, organ, "cmd_validate"),
        organ_id=organ,
        action="cmd_validate",
    )

    # _enqueue_done_audit_recheck
    recheck_ops = tmp_path / "ops_recheck"
    recheck_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(recheck_ops))
        qpath = done_cmd_cell._enqueue_done_audit_recheck(
            recheck_ops,
            done_path=done_path,
            done_data={"conversation_id": "cid-mg01-001", "slot": "mg01_slot"},
            audit_result={
                "claims_match_receipts": False,
                "status": "mismatch",
                "reasons": ["missing_test_receipt"],
            },
            source="mg01_test",
        )
    assert qpath is not None and qpath.is_file()
    _assert_paired_effective(
        _events_for(recheck_ops, organ, "enqueue_done_audit_recheck"),
        organ_id=organ,
        action="enqueue_done_audit_recheck",
    )


# ---------------------------------------------------------------------------
# 5. done_honesty_cell.py
# ---------------------------------------------------------------------------


def test_done_honesty_cell_wiring(ops_dir: Path, tmp_path: Path) -> None:
    organ = "fractalpus.bus_cells.done_honesty_cell"
    deliv = tmp_path / "deliverable.md"
    deliv.write_text("pytest -q\n5 passed in 0.2s\nexit code 0\n", encoding="utf-8")
    done_path = tmp_path / "DONE.json"
    done_payload = {
        "schema_version": "1.0",
        "slot": "honesty_slot",
        "conversation_id": "cid-honesty-1",
        "status": "completed",
        "deliverable_path": str(deliv),
        "completed_utc": "2026-12-27T12:00:00Z",
        "verification": {
            "command": "pytest -q",
            "exit_code": 0,
            "tests_passed": 5,
            "tests_failed": 0,
        },
    }
    done_path.write_text(json.dumps(done_payload, indent=2), encoding="utf-8")

    report = done_honesty_cell.validate_done_sentinel(
        done_path,
        expected_cid="cid-honesty-1",
        expected_slot="honesty_slot",
    )
    assert report["valid"] is True
    _assert_paired_effective(
        _events_for(ops_dir, organ, "assess_done_honesty"),
        organ_id=organ,
        action="assess_done_honesty",
    )


# ---------------------------------------------------------------------------
# 6. durable_inbox_cell.py
# ---------------------------------------------------------------------------


def test_durable_inbox_cell_wiring(ops_dir: Path, tmp_path: Path) -> None:
    organ = "fractalpus.bus_cells.durable_inbox_cell"
    inbox_dir = ops_dir / "bus_inbox"

    sentinel = durable_inbox_cell.write_durable_inbox_sentinel(
        "cid-inbox-1",
        "durable payload",
        error="HTTP 404",
        inbox_dir=inbox_dir,
    )
    assert sentinel.is_file()
    _assert_paired_effective(
        _events_for(ops_dir, organ, "write_durable_inbox_sentinel"),
        organ_id=organ,
        action="write_durable_inbox_sentinel",
    )

    msgs = durable_inbox_cell.read_durable_inbox("cid-inbox-1", inbox_dir=inbox_dir)
    assert len(msgs) == 1
    assert msgs[0]["message"] == "durable payload"
    _assert_paired_effective(
        _events_for(ops_dir, organ, "read_durable_inbox"),
        organ_id=organ,
        action="read_durable_inbox",
    )

    empty_ops = tmp_path / "ops_inbox_empty"
    empty_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(empty_ops))
        empty_msgs = durable_inbox_cell.read_durable_inbox("cid-missing", inbox_dir=inbox_dir)
    assert empty_msgs == []
    _assert_invoked_only(
        _events_for(empty_ops, organ, "read_durable_inbox"),
        organ_id=organ,
        action="read_durable_inbox",
    )

    grouped = durable_inbox_cell.scan_durable_inbox(inbox_dir=inbox_dir)
    assert "cid-inbox-1" in grouped
    assert len(grouped["cid-inbox-1"]) == 1
    _assert_paired_effective(
        _events_for(ops_dir, organ, "scan_durable_inbox"),
        organ_id=organ,
        action="scan_durable_inbox",
    )


# ---------------------------------------------------------------------------
# 7. glob_reservation_cell.py
# ---------------------------------------------------------------------------


def test_glob_reservation_cell_wiring(ops_dir: Path, tmp_path: Path) -> None:
    organ = "fractalpus.bus_cells.glob_reservation_cell"
    rec = glob_reservation_cell._make_reservation_record(
        slot="slot-res-1",
        owned_globs=["src/module_a.py"],
        ticket_issue="42",
    )
    assert rec["status"] == "reserving"
    token = rec["reservation_token"]
    _assert_paired_effective(
        _events_for(ops_dir, organ, "make_reservation_record"),
        organ_id=organ,
        action="make_reservation_record",
    )

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps({"project_id": "proj-1", "conversations": [rec]}, indent=2),
        encoding="utf-8",
    )
    glob_reservation_cell._remove_reservation_by_token_locked(manifest_path, token)
    after_remove = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert after_remove["conversations"] == []
    _assert_paired_effective(
        _events_for(ops_dir, organ, "remove_reservation_by_token_locked"),
        organ_id=organ,
        action="remove_reservation_by_token_locked",
    )

    expired_entry = {
        "status": "reserving",
        "slot": "slot-expired",
        "reserve_utc": "2020-01-01T00:00:00Z",
        "reserve_expires_utc": "2020-01-01T00:02:00Z",
        "reservation_token": "tok-expired",
    }
    kept_entry = {
        "status": "running",
        "slot": "slot-live",
        "conversation_id": "cid-live",
    }
    kept = glob_reservation_cell._prune_expired_reservations([expired_entry, kept_entry])
    assert len(kept) == 1
    assert kept[0]["slot"] == "slot-live"
    _assert_paired_effective(
        _events_for(ops_dir, organ, "prune_expired_reservations"),
        organ_id=organ,
        action="prune_expired_reservations",
    )


# ---------------------------------------------------------------------------
# 8. manifest_launch_cell.py
# ---------------------------------------------------------------------------


def test_manifest_launch_cell_wiring(
    ops_dir: Path,
    tmp_path: Path,
) -> None:
    organ = "fractalpus.bus_cells.manifest_launch_cell"
    manifest_path = tmp_path / "launch_manifest.json"
    tok = "tok-commit-mg01"
    manifest_path.write_text(
        json.dumps(
            {
                "project_id": "proj-mg01",
                "conversations": [
                    {
                        "status": "reserving",
                        "slot": "slot-commit-1",
                        "owned_globs": ["src/a.py"],
                        "reservation_token": tok,
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    manifest_launch_cell._commit_reservation_record_locked(
        manifest_path,
        proj_id="proj-mg01",
        slot="slot-commit-1",
        reservation_token=tok,
        rec={
            "status": "running",
            "slot": "slot-commit-1",
            "conversation_id": "cid-commit-1",
            "owned_globs": ["src/a.py"],
        },
    )
    committed = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert len(committed["conversations"]) == 1
    assert committed["conversations"][0]["conversation_id"] == "cid-commit-1"
    _assert_paired_effective(
        _events_for(ops_dir, organ, "commit_reservation_record_locked"),
        organ_id=organ,
        action="commit_reservation_record_locked",
    )

    repo_root = tmp_path / "repo"
    (repo_root / "pkg").mkdir(parents=True, exist_ok=True)
    scout_files: list[str] = []
    for i in range(10):
        rel = f"pkg/scout_{i}.py"
        (repo_root / rel).write_text(f"def fn_{i}():\n    return {i}\n", encoding="utf-8")
        scout_files.append(rel)

    lanes = [
        {
            "entry": {
                "slot": "scout_lane_10",
                "role": "scout",
                "title": "Scout 10 concrete files",
                "owned_globs": scout_files,
            },
            "pcp_role": "scout",
            "tags": ["scout"],
        },
        {
            "entry": {
                "slot": "builder_lane_b",
                "role": "builder",
                "title": "Builder lane",
                "owned_globs": ["other/mod_b.py"],
            },
            "pcp_role": "builder",
            "tags": [],
        },
    ]

    ranked, _warnings = manifest_launch_cell._plan_manifest_launch_order_with_auction(
        lanes,
        repo_root=repo_root,
        ops_dir=ops_dir,
    )
    assert len(ranked) == 2
    assert all("auction_score" in lane["entry"] for lane in ranked)
    _assert_paired_effective(
        _events_for(ops_dir, organ, "plan_manifest_launch_order_with_auction"),
        organ_id=organ,
        action="plan_manifest_launch_order_with_auction",
    )

    # Verify the concrete[:8] cap is gone: ALL 10 concrete files contribute to VoI valuation.
    first_8_targets = manifest_launch_cell._scan_repo_targets(repo_root, paths=scout_files[:8])
    all_10_targets = manifest_launch_cell._scan_repo_targets(repo_root, paths=scout_files)
    assert len(all_10_targets) == len(scout_files)
    first_8_tokens = sum(t.estimated_tokens for t in first_8_targets)
    all_10_tokens = sum(t.estimated_tokens for t in all_10_targets)
    assert all_10_tokens > first_8_tokens

    voi_res = manifest_launch_cell._apply_voi_scout_allocation(
        list(ranked),
        repo_root=repo_root,
        ops_dir=ops_dir,
    )
    assert voi_res is not None
    scout_val = voi_res["valuations"]["scout_lane_10"]
    assert scout_val["estimated_tokens"] == max(100, all_10_tokens)
    assert scout_val["estimated_tokens"] > first_8_tokens
    _assert_paired_effective(
        _events_for(ops_dir, organ, "apply_voi_scout_allocation"),
        organ_id=organ,
        action="apply_voi_scout_allocation",
    )


# ---------------------------------------------------------------------------
# 9. Fail-open resilience
# ---------------------------------------------------------------------------


def test_bus_cells_fail_open_when_ledger_down(
    ops_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("ledger down")

    monkeypatch.setattr(ledger_emitter, "record_organ_activation", _boom)
    monkeypatch.setattr(
        budget_circuit_cell.config_loader,
        "resolve_github",
        lambda cwd=None: {"repo": "org/fractalpus-test", "enforce_issue_binding": True},
    )

    bb_res = blackboard_cell.blackboard_post(
        scope="mg01_failopen",
        kind="note",
        message="still works",
        ops_dir=str(ops_dir),
        blackboard_dir=str(ops_dir / "blackboard"),
        use_stigmergic=False,
    )
    assert isinstance(bb_res, dict)

    bp_res = cs_transport_cell.record_cs_backpressure(
        status_code=503,
        retry_after_s=2.0,
        ops_dir=ops_dir,
    )
    assert bp_res["status_code"] == 503

    sentinel = durable_inbox_cell.write_durable_inbox_sentinel(
        "cid-failopen",
        "still queued",
        error="HTTP 404",
        inbox_dir=tmp_path / "failopen_inbox",
    )
    assert sentinel.is_file()

    res_rec = glob_reservation_cell._make_reservation_record(
        slot="slot-failopen",
        owned_globs=["src/x.py"],
        ticket_issue="99",
    )
    assert res_rec["status"] == "reserving"

    budget_circuit_cell._enforce_gh_issue_binding(
        slot="slot-failopen",
        level="l1",
        epic_issue="99",
        ticket_issue="100",
    )
