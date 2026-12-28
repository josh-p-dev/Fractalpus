"""Behavioral wiring tests for fractalpus.comms, stigmergic_board, and infra.

Exercises all three packages end-to-end using public APIs, public environment
variables (FRACTALPUS_OPS_DIR, FRACTALPUS_CARD_HINTS_PATH,
FRACTALPUS_CARD_HINTS_MAX_BYTES), tmp_path isolation, and injected public
callbacks (transport, disk_usage_fn, clock). Verifies paired invoked+effective
DecisionContractV1/DecisionEffectV1 records in capability_ledger.jsonl.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import fractalpus.bus as bus_pkg

from fractalpus.comms.auto_push import handle_auto_push_event
from fractalpus.comms.coalescer import DigestCoalescer
from fractalpus.comms.directory import (
    is_idempotency_key_acked,
    record_acked_idempotency_key,
    register_entry,
    resolve_address,
    resolve_comms_ops_dir,
    spool_to_inbox,
    subscribe_topic,
)
from fractalpus.comms.envelope import (
    CommsEnvelopeV1,
    EnvelopeKind,
    EnvelopePriority,
    make_envelope,
    redact_payload,
)
from fractalpus.comms.federation import (
    get_federation_status,
    load_federation_mesh,
    publish_federated_event,
    register_federated_repo,
    subscribe_repo_topic,
    unregister_federated_repo,
    validate_federation_path,
)
from fractalpus.comms.router import (
    default_live_transport,
    route_envelope,
    send_comms_message,
)
from fractalpus.infra.card_hints import (
    CARD_HINTS_MAX_BYTES_ENV,
    CARD_HINTS_MAX_ENTRIES_ENV,
    CARD_HINTS_PATH_ENV,
    lookup_card_hint,
    prune_card_hints,
    register_card_hint,
    resolve_card_hints_path,
)
from fractalpus.infra.resilience import (
    CircuitConfig,
    CircuitOpenError,
    CircuitRegistry,
    CircuitState,
    ErrorClass,
    classify_error,
)
from fractalpus.infra.volume_pool import (
    POOL_ROOT_OVERRIDE_ENV,
    VolumeInfo,
    build_pool_paths,
    discover_local_volumes,
    select_best_volume,
)
from fractalpus.octopus_ledger.emitter import read_ledger_events
from fractalpus.stigmergic_board.board import (
    StigmergicBoard,
    resolve_shared_board_dir,
)
from fractalpus.stigmergic_board.pheromone import (
    Pheromone,
    VALID_PHEROMONE_KINDS,
    normalize_scope,
)
from fractalpus.stigmergic_board.privacy import (
    LeakageError,
    PrivacyViolationError,
    sanitize_public_text,
    validate_no_secrets,
)


def _setup_ops_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    return ops_dir


def _events_for_organ(
    ops_dir: Path,
    organ_id: str,
    action: str | None = None,
) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for event in read_ledger_events(ops_dir=ops_dir):
        if event.get("organ_id") != organ_id:
            continue
        if action is not None:
            detail = event.get("detail")
            if not isinstance(detail, dict) or detail.get("action") != action:
                continue
        matches.append(event)
    return matches


def _assert_paired_ledger_contract(
    ops_dir: Path,
    organ_id: str,
    action: str,
) -> dict[str, Any]:
    ledger_path = ops_dir / "capability_ledger.jsonl"
    assert ledger_path.is_file(), f"missing ledger file at {ledger_path}"

    events = _events_for_organ(ops_dir, organ_id, action)
    invoked = [
        (idx, ev) for idx, ev in enumerate(events) if ev.get("event_type") == "invoked"
    ]
    effective = [
        (idx, ev) for idx, ev in enumerate(events) if ev.get("event_type") == "effective"
    ]
    assert invoked, f"expected invoked event for {organ_id}:{action}, got {events}"
    assert effective, f"expected effective event for {organ_id}:{action}, got {events}"

    inv_by_exec: dict[str, tuple[int, dict[str, Any]]] = {}
    for idx, ev in invoked:
        exec_id = str(ev.get("execution_id") or "")
        assert exec_id, f"missing execution_id on invoked {organ_id}:{action}"
        assert ev.get("provenance") == "live_execution"
        inv_by_exec[exec_id] = (idx, ev)

    matched_eff: dict[str, Any] | None = None
    for eff_idx, eff in effective:
        exec_id = str(eff.get("execution_id") or "")
        assert exec_id, f"missing execution_id on {organ_id}:{action}"
        assert exec_id in inv_by_exec, (
            f"effective event {exec_id} lacks matching invoked event for {organ_id}:{action}"
        )
        inv_idx, inv_ev = inv_by_exec[exec_id]
        assert inv_idx < eff_idx, (
            f"invoked event must precede effective event for {organ_id}:{action} ({exec_id})"
        )
        assert eff.get("provenance") == "live_execution"
        assert inv_ev.get("provenance") == "live_execution"

        detail = eff.get("detail")
        assert isinstance(detail, dict)
        contract = detail.get("decision_contract")
        effect = detail.get("decision_effect")
        assert isinstance(contract, dict)
        assert isinstance(effect, dict)
        assert contract.get("schema_version") == "DecisionContractV1"
        assert contract.get("producer_id") == organ_id
        assert effect.get("schema_version") == "DecisionEffectV1"
        assert effect.get("producer_id") == organ_id

        delta = effect.get("behavioral_delta")
        assert isinstance(delta, dict)
        assert "changed" in delta
        assert "before" in delta
        assert "after" in delta
        receipt_id = delta.get("receipt_id")
        assert isinstance(receipt_id, str)
        assert receipt_id.strip()
        assert receipt_id.strip() != "None"
        matched_eff = eff

    assert matched_eff is not None
    return matched_eff


def _assert_noop_invoked_only(
    ops_dir: Path,
    organ_id: str,
    action: str,
    *,
    circuit: str,
) -> dict[str, Any]:
    events = _events_for_organ(ops_dir, organ_id, action)
    matching = [
        ev
        for ev in events
        if isinstance(ev.get("detail"), dict) and ev["detail"].get("circuit") == circuit
    ]
    assert matching, f"expected no-op invoked event for {organ_id}:{action} ({circuit})"
    assert not any(ev.get("event_type") == "effective" for ev in matching), (
        f"no-op {organ_id}:{action} ({circuit}) must not emit effective event: {matching}"
    )
    inv = matching[-1]
    assert inv.get("event_type") == "invoked"
    assert inv.get("provenance") == "live_execution"
    effect = inv["detail"].get("decision_effect")
    assert isinstance(effect, dict)
    assert effect.get("schema_version") == "DecisionEffectV1"
    assert effect.get("claimed_state") == "INVOKED"
    delta = effect.get("behavioral_delta")
    assert isinstance(delta, dict)
    assert delta.get("changed") is False
    receipt_id = delta.get("receipt_id")
    assert isinstance(receipt_id, str)
    assert receipt_id.strip()
    assert receipt_id.strip() != "None"
    return inv


# ---------------------------------------------------------------------------
# 1. fractalpus.comms
# ---------------------------------------------------------------------------


def test_comms_envelope_redaction_roundtrip_and_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = _setup_ops_dir(tmp_path, monkeypatch)

    fake_token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    fake_api_key = "sk-" + "proj-1234567890abcdef1234"
    redacted = redact_payload(
        {
            "api_key": fake_api_key,
            "llm_tokens_used": 42,
            "note": f"leaked {fake_token}",
        }
    )
    assert redacted["api_key"] == "[REDACTED]"
    assert redacted["llm_tokens_used"] == 42
    assert fake_token not in redacted["note"]

    env = make_envelope(
        to="@l0",
        kind=EnvelopeKind.BLOCKED,
        message=f"Need help with token={fake_token}",
        payload={"nested": {"password": "super-secret-value"}, "ok": True},
        sender_cid="11111111-1111-1111-1111-111111111111",
        sender_role="worker",
    )
    assert isinstance(env, CommsEnvelopeV1)
    assert env.priority == EnvelopePriority.URGENT
    assert fake_token not in env.message
    assert env.payload["nested"]["password"] == "[REDACTED]"
    assert env.payload["ok"] is True

    rebuilt = CommsEnvelopeV1.from_dict(env.to_dict())
    assert rebuilt.envelope_id == env.envelope_id
    assert rebuilt.idempotency_key == env.idempotency_key
    assert rebuilt.kind == EnvelopeKind.BLOCKED

    push_text = env.render_push_text()
    assert "[COMMS:URGENT:BLOCKED]" in push_text
    assert fake_token not in push_text

    _assert_paired_ledger_contract(ops_dir, "fractalpus.comms.envelope", "redact_payload")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.comms.envelope", "make_envelope")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.comms.envelope", "render_push_text")


def test_comms_directory_resolution_spool_and_idempotency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = _setup_ops_dir(tmp_path, monkeypatch)
    assert resolve_comms_ops_dir().resolve() == ops_dir.resolve()

    l0_cid = "00000000-0000-0000-0000-000000000001"
    cos_cid = "00000000-0000-0000-0000-000000000002"
    worker_cid = "00000000-0000-0000-0000-000000000003"

    register_entry("@l0", l0_cid, role="l0", level="L0", ops_dir=ops_dir)
    register_entry(
        "@cos",
        cos_cid,
        role="chief_of_staff",
        level="L1",
        parent_cid=l0_cid,
        owned_globs=["fractalpus/comms/**"],
        ops_dir=ops_dir,
    )
    register_entry(
        "@worker-1",
        worker_cid,
        role="worker",
        parent_cid=cos_cid,
        ops_dir=ops_dir,
    )
    subscribe_topic("#pr-ready", "@cos", ops_dir=ops_dir)

    assert [r["conversation_id"] for r in resolve_address("@l0", ops_dir=ops_dir)] == [l0_cid]
    assert cos_cid in [r["conversation_id"] for r in resolve_address("#pr-ready", ops_dir=ops_dir)]
    assert cos_cid in [
        r["conversation_id"]
        for r in resolve_address("@parent", sender_cid=worker_cid, ops_dir=ops_dir)
    ]
    assert cos_cid in [
        r["conversation_id"]
        for r in resolve_address("@owner:fractalpus/comms/router.py", ops_dir=ops_dir)
    ]

    env = make_envelope(to="@cos", kind=EnvelopeKind.PR_READY, message="PR open")
    first_spool = spool_to_inbox(cos_cid, env, ops_dir=ops_dir, logical_key="@cos")
    assert first_spool["spooled"] is True
    assert first_spool["duplicate"] is False

    dup_spool = spool_to_inbox(cos_cid, env, ops_dir=ops_dir, logical_key="@cos")
    assert dup_spool["spooled"] is False
    assert dup_spool["duplicate"] is True

    idem_key = "idem-ack-check-001"
    assert is_idempotency_key_acked(cos_cid, idem_key, ops_dir=ops_dir) is False
    assert record_acked_idempotency_key(cos_cid, idem_key, ops_dir=ops_dir) is False
    assert is_idempotency_key_acked(cos_cid, idem_key, ops_dir=ops_dir) is True
    assert record_acked_idempotency_key(cos_cid, idem_key, ops_dir=ops_dir) is True

    _assert_paired_ledger_contract(ops_dir, "fractalpus.comms.directory", "resolve_address")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.comms.directory", "spool_to_inbox")


def test_comms_coalescer_append_milestone_and_wave_flush(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = _setup_ops_dir(tmp_path, monkeypatch)
    coalescer = DigestCoalescer(ops_dir=ops_dir, milestone_batch_size=3)

    e1 = make_envelope(to="@l0", kind=EnvelopeKind.PROGRESS, message="tick 1")
    e2 = make_envelope(to="@l0", kind=EnvelopeKind.MERGED, message="pr merged 2")
    e3 = make_envelope(to="@l0", kind=EnvelopeKind.DIGEST, message="milestone 3")

    r1 = coalescer.append(e1)
    assert r1["coalesced"] is True
    assert r1["duplicate"] is False
    assert r1["should_flush"] is False

    r1_dup = coalescer.append(e1)
    assert r1_dup["duplicate"] is True

    r2 = coalescer.append(e2)
    assert r2["should_flush"] is False

    r3 = coalescer.append(e3)
    assert r3["should_flush"] is True
    assert len(coalescer.pending()) >= 3

    flushed = coalescer.flush(reason="milestone_batch", target="@l0")
    assert flushed is not None
    assert flushed.kind == EnvelopeKind.DIGEST
    assert "tick 1" in flushed.message
    assert "milestone 3" in flushed.message
    assert not coalescer.pending()

    # wave_complete=True triggers flush signal even below milestone_batch_size
    e4 = make_envelope(to="@l0", kind=EnvelopeKind.PROGRESS, message="final tick")
    r4 = coalescer.append(e4, wave_complete=True)
    assert r4["should_flush"] is True
    wave_flushed = coalescer.flush(reason="wave_complete", target="@l0")
    assert wave_flushed is not None
    assert "final tick" in wave_flushed.message

    _assert_paired_ledger_contract(ops_dir, "fractalpus.comms.coalescer", "append")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.comms.coalescer", "flush")


def test_comms_router_priority_paths_and_default_live_transport(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = _setup_ops_dir(tmp_path, monkeypatch)
    l0_cid = "10000000-0000-0000-0000-000000000001"
    cos_cid = "10000000-0000-0000-0000-000000000002"
    register_entry("@l0", l0_cid, role="l0", level="L0", ops_dir=ops_dir)
    register_entry("@cos", cos_cid, role="chief_of_staff", level="L1", ops_dir=ops_dir)
    subscribe_topic("#pr-ready", "@cos", ops_dir=ops_dir)

    delivered_calls: list[tuple[str, str]] = []

    def _ok_transport(cid: str, text: str, envelope: CommsEnvelopeV1) -> dict[str, Any]:
        delivered_calls.append((cid, envelope.kind.value))
        return {"ok": True, "transport": "test_live", "cid": cid}

    # DIGEST coalesces without waking @l0 until wave_complete=True
    d1 = send_comms_message(
        "@l0",
        EnvelopeKind.PROGRESS,
        message="step one",
        ops_dir=ops_dir,
        transport=_ok_transport,
        milestone_batch_size=5,
    )
    assert d1["delivery_state"] == "coalesced_digest"
    assert d1["woke_l0"] is False

    d2 = send_comms_message(
        "@l0",
        EnvelopeKind.PROGRESS,
        message="step two",
        ops_dir=ops_dir,
        transport=_ok_transport,
        wave_complete=True,
        milestone_batch_size=5,
    )
    assert d2["delivery_state"] == "pushed_live"
    assert d2["woke_l0"] is True

    # PR_READY routes to #pr-ready (@cos) without waking @l0
    pr_res = send_comms_message(
        "#pr-ready",
        EnvelopeKind.PR_READY,
        message="PR ready",
        ops_dir=ops_dir,
        transport=_ok_transport,
    )
    assert pr_res["delivery_state"] == "pushed_live"
    assert pr_res["woke_l0"] is False
    assert pr_res["fallback_to_l0"] is False
    assert (cos_cid, "PR_READY") in delivered_calls

    # Duplicate urgent delivery is suppressed after first ack
    urgent_env = make_envelope(to="@l0", kind=EnvelopeKind.BLOCKED, message="blocked now")
    u1 = route_envelope(urgent_env, ops_dir=ops_dir, transport=_ok_transport)
    assert u1["delivery_state"] == "pushed_live"
    u2 = route_envelope(urgent_env, ops_dir=ops_dir, transport=_ok_transport)
    assert u2["delivery_state"] == "duplicate_suppressed"

    # default_live_transport handles empty cid cleanly and classifies error_class
    empty_res = default_live_transport("", "ping", urgent_env)
    assert empty_res["ok"] is False
    assert empty_res["transport"] == "unavailable"
    assert empty_res["error_class"] in {ec.value for ec in ErrorClass}

    _assert_paired_ledger_contract(ops_dir, "fractalpus.comms.router", "route_envelope")


@pytest.mark.parametrize(
    ("exc", "expected_class"),
    [
        (TimeoutError("request timed out"), ErrorClass.TRANSIENT),
        (RuntimeError("HTTP 429 too many requests rate limit"), ErrorClass.RATE_LIMIT),
        (RuntimeError("401 unauthorized invalid api key"), ErrorClass.PERMANENT),
    ],
)
def test_comms_router_transport_failure_classifies_error_class(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc: Exception,
    expected_class: ErrorClass,
) -> None:
    ops_dir = _setup_ops_dir(tmp_path, monkeypatch)
    target_cid = "20000000-0000-0000-0000-000000000001"
    register_entry("@l0", target_cid, role="l0", level="L0", ops_dir=ops_dir)

    assert classify_error(exc) == expected_class

    def _failing_transport(cid: str, text: str, envelope: CommsEnvelopeV1) -> dict[str, Any]:
        del cid, text, envelope
        raise exc

    env = make_envelope(
        to="@l0",
        kind=EnvelopeKind.BLOCKED,
        message=f"trigger {expected_class.value}",
    )
    res = route_envelope(env, ops_dir=ops_dir, transport=_failing_transport)
    assert res["delivery_state"] == "spooled_inbox"
    assert res["spooled_count"] >= 1
    assert res["deliveries"]
    delivery = res["deliveries"][0]
    assert delivery["reason"] == "transport_failed"
    assert delivery["error_class"] == expected_class.value

    _assert_paired_ledger_contract(ops_dir, "fractalpus.comms.router", "route_envelope")


def test_comms_router_live_transport_sent_true_does_not_spool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = _setup_ops_dir(tmp_path, monkeypatch)
    target_cid = "21000000-0000-0000-0000-000000000001"
    register_entry("@l0", target_cid, role="l0", level="L0", ops_dir=ops_dir)

    sent_calls: list[tuple[str, str, bool]] = []

    def _fake_send(cid: str, text: str, *, allow_file_inbox: bool = False) -> dict[str, Any]:
        sent_calls.append((cid, text, allow_file_inbox))
        return {
            "conversation_id": cid,
            "sent": True,
            "transport": "rpc:SendMessage",
            "http_status": 200,
        }

    monkeypatch.setattr(
        bus_pkg,
        "resolve_org_bus",
        lambda: SimpleNamespace(send_conversation_message=_fake_send),
    )

    env = make_envelope(to="@l0", kind=EnvelopeKind.BLOCKED, message="live rpc check")
    direct = default_live_transport(target_cid, env.render_push_text(), env)
    assert direct["ok"] is True
    assert direct["transport"] == "rpc:SendMessage"
    assert sent_calls and sent_calls[-1][0] == target_cid

    routed = route_envelope(env, ops_dir=ops_dir, transport=default_live_transport)
    assert routed["delivery_state"] == "pushed_live"
    assert routed["pushed_count"] >= 1
    assert routed["spooled_count"] == 0
    assert routed["deliveries"][0]["state"] == "pushed_live"
    assert routed["deliveries"][0]["transport"] == "rpc:SendMessage"
    inbox_dir = ops_dir / "comms" / "inboxes"
    assert not (inbox_dir.exists() and list(inbox_dir.rglob("*.json")))

    _assert_paired_ledger_contract(ops_dir, "fractalpus.comms.router", "default_live_transport")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.comms.router", "route_envelope")


@pytest.mark.parametrize(
    ("failure_payload", "expected_class"),
    [
        ({"ok": False, "http_status": 429, "error": "busy"}, ErrorClass.RATE_LIMIT),
        ({"ok": False, "error": "HTTP 401"}, ErrorClass.PERMANENT),
    ],
)
def test_comms_router_structured_failure_dict_error_class(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_payload: dict[str, Any],
    expected_class: ErrorClass,
) -> None:
    ops_dir = _setup_ops_dir(tmp_path, monkeypatch)
    target_cid = "22000000-0000-0000-0000-000000000001"
    register_entry("@l0", target_cid, role="l0", level="L0", ops_dir=ops_dir)

    monkeypatch.setattr(
        bus_pkg,
        "resolve_org_bus",
        lambda: SimpleNamespace(send_conversation_message=lambda *a, **kw: dict(failure_payload)),
    )

    env = make_envelope(
        to="@l0",
        kind=EnvelopeKind.BLOCKED,
        message=f"structured failure {expected_class.value}",
    )
    direct = default_live_transport(target_cid, env.render_push_text(), env)
    assert direct["ok"] is False
    assert direct["error_class"] == expected_class.value

    routed_live = route_envelope(env, ops_dir=ops_dir, transport=default_live_transport)
    assert routed_live["delivery_state"] == "spooled_inbox"
    assert routed_live["deliveries"][0]["error_class"] == expected_class.value

    env_direct = make_envelope(
        to="@l0",
        kind=EnvelopeKind.BLOCKED,
        message=f"direct dict failure {expected_class.value}",
    )
    routed_dict = route_envelope(
        env_direct,
        ops_dir=ops_dir,
        transport=lambda cid, text, envelope: dict(failure_payload),
    )
    assert routed_dict["delivery_state"] == "spooled_inbox"
    assert routed_dict["deliveries"][0]["error_class"] == expected_class.value

    _assert_paired_ledger_contract(ops_dir, "fractalpus.comms.router", "route_envelope")


def test_comms_auto_push_done_pr_create_and_stop_silence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = _setup_ops_dir(tmp_path, monkeypatch)
    parent_cid = "30000000-0000-0000-0000-000000000001"
    cos_cid = "30000000-0000-0000-0000-000000000002"
    worker_cid = "30000000-0000-0000-0000-000000000003"
    register_entry("@l0", parent_cid, role="l0", level="L0", ops_dir=ops_dir)
    register_entry("@cos", cos_cid, role="chief_of_staff", level="L1", ops_dir=ops_dir)
    register_entry("@worker", worker_cid, role="worker", parent_cid=parent_cid, ops_dir=ops_dir)
    subscribe_topic("#pr-ready", "@cos", ops_dir=ops_dir)

    def _ok_transport(cid: str, text: str, envelope: CommsEnvelopeV1) -> dict[str, Any]:
        return {"ok": True, "transport": "test_live", "cid": cid}

    # Trigger 1: DONE.json write event with PR URL
    done_file = tmp_path / "DONE.json"
    done_payload = {
        "status": "done",
        "summary": "Finished wiring slice",
        "pr_url": "https://github.com/org/repo/pull/101",
    }
    done_file.write_text(json.dumps(done_payload), encoding="utf-8")
    done_event = {
        "tool_name": "write_file",
        "tool_input": {"path": str(done_file), "content": json.dumps(done_payload)},
        "conversation_id": worker_cid,
        "cwd": str(tmp_path),
    }
    done_res = handle_auto_push_event(done_event, ops_dir=ops_dir, transport=_ok_transport)
    assert done_res["triggered"] is True
    done_kinds = {a["kind"] for a in done_res["actions"]}
    assert "DONE" in done_kinds
    assert "PR_READY" in done_kinds

    done_dup = handle_auto_push_event(done_event, ops_dir=ops_dir, transport=_ok_transport)
    assert done_dup["duplicate_suppressed"] is True

    # Trigger 2: gh pr create shell output
    pr_event = {
        "tool_name": "run_command",
        "tool_input": {"CommandLine": "gh pr create --title test --body body"},
        "tool_output": "https://github.com/org/repo/pull/202",
        "conversation_id": worker_cid,
        "cwd": str(tmp_path),
    }
    pr_res = handle_auto_push_event(pr_event, ops_dir=ops_dir, transport=_ok_transport)
    assert pr_res["triggered"] is True
    assert any(a["trigger"] == "gh_pr_create" and a["kind"] == "PR_READY" for a in pr_res["actions"])

    # Trigger 3: Stop event without DONE.json and without receipt creates silence marker
    before_stop_events = _events_for_organ(
        ops_dir, "fractalpus.comms.auto_push", "handle_auto_push_event"
    )
    silent_ws = tmp_path / "silent_ws"
    silent_ws.mkdir()
    silent_cid = "30000000-0000-0000-0000-000000000099"
    stop_event = {
        "hook_event_name": "Stop",
        "conversation_id": silent_cid,
        "cwd": str(silent_ws),
        "workspace_paths": [str(silent_ws)],
    }
    stop_res = handle_auto_push_event(
        stop_event,
        ops_dir=ops_dir,
        transport=_ok_transport,
        push_heartbeat_alert_on_stop=True,
    )
    assert stop_res["triggered"] is True
    assert stop_res["silence_marker"] is not None
    assert Path(stop_res["silence_marker"]).is_file()
    heartbeat_actions = [a for a in stop_res["actions"] if a["kind"] == "HEARTBEAT_ALERT"]
    assert heartbeat_actions
    hb_receipt_key = heartbeat_actions[0].get("receipt_key")
    assert isinstance(hb_receipt_key, str) and hb_receipt_key.strip() and hb_receipt_key != "None"

    after_stop_events = _events_for_organ(
        ops_dir, "fractalpus.comms.auto_push", "handle_auto_push_event"
    )
    stop_eff_events = [
        ev
        for ev in after_stop_events[len(before_stop_events) :]
        if ev.get("event_type") == "effective"
    ]
    assert stop_eff_events
    stop_receipt = stop_eff_events[-1]["detail"]["decision_effect"]["behavioral_delta"][
        "receipt_id"
    ]
    assert isinstance(stop_receipt, str) and stop_receipt.strip() and stop_receipt != "None"
    assert stop_receipt == hb_receipt_key

    _assert_paired_ledger_contract(ops_dir, "fractalpus.comms.auto_push", "handle_auto_push_event")


def test_comms_federation_mesh_validation_publish_and_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = _setup_ops_dir(tmp_path, monkeypatch)

    # Hard Privacy Rail & OS path hazard rejections
    for bad_path in (
        str(tmp_path / ".env"),
        str(tmp_path / "keys" / "id_rsa"),
        str(tmp_path / "cert.pem"),
        str(tmp_path / "credentials.json"),
        str(tmp_path / ".." / "escape"),
        "relative/path/repo",
        "C:drive-relative",
        "C:\\repo\\file.txt:ads_stream",
        str(tmp_path) + "\x00bad",
    ):
        with pytest.raises(ValueError):
            validate_federation_path(bad_path)

    valid_local = validate_federation_path(tmp_path / "peer_repo")
    assert Path(valid_local).is_absolute()
    assert validate_federation_path("remote://org/repo", allow_remote=True) == "remote://org/repo"

    peer_repo = tmp_path / "peer_repo"
    peer_ops = peer_repo / ".ops"
    peer_ops.mkdir(parents=True)
    peer_l0 = "40000000-0000-0000-0000-000000000001"
    register_entry("@l0", peer_l0, role="l0", level="L0", ops_dir=peer_ops)

    registered = register_federated_repo(
        "peer-alpha",
        peer_repo,
        ops_dir=ops_dir,
        remote_ops_dir=peer_ops,
        transport_mode="local_inbox",
        target_address="@l0",
    )
    assert registered["repo_id"] == "peer-alpha"

    sub_res = subscribe_repo_topic("peer-alpha", "contract-change", ops_dir=ops_dir)
    assert "#contract-change" in sub_res["subscribed_topics"]

    mesh = load_federation_mesh(ops_dir=ops_dir)
    assert "peer-alpha" in mesh["repos"]

    seen: list[str] = []

    def _peer_transport(cid: str, text: str, envelope: CommsEnvelopeV1) -> dict[str, Any]:
        seen.append(cid)
        return {"ok": True, "transport": "test_fed", "cid": cid}

    pub_res = publish_federated_event(
        "upstream-core",
        "contract-change",
        {"schema": "v2", "breaking": True},
        message="Schema updated",
        ops_dir=ops_dir,
        transport=_peer_transport,
    )
    assert pub_res["ok"] is True
    assert pub_res["llm_tokens_used"] == 0
    assert "peer-alpha" in pub_res["matched_repos"]
    assert peer_l0 in seen

    status = get_federation_status(ops_dir=ops_dir)
    assert status["repo_count"] >= 1
    assert "peer-alpha" in status["repos"]
    assert status["recent_events"]

    unreg = unregister_federated_repo("peer-alpha", ops_dir=ops_dir)
    assert unreg["removed"] is True
    assert "peer-alpha" not in load_federation_mesh(ops_dir=ops_dir)["repos"]

    _assert_paired_ledger_contract(ops_dir, "fractalpus.comms.federation", "register_federated_repo")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.comms.federation", "subscribe_repo_topic")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.comms.federation", "publish_federated_event")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.comms.federation", "get_federation_status")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.comms.federation", "unregister_federated_repo")


# ---------------------------------------------------------------------------
# 2. fractalpus.stigmergic_board
# ---------------------------------------------------------------------------


def test_stigmergic_board_lifecycle_recall_and_digest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = _setup_ops_dir(tmp_path, monkeypatch)
    board_dir = resolve_shared_board_dir(ops_dir=ops_dir)
    board = StigmergicBoard(board_dir=board_dir)
    try:
        t0 = 1_700_000_000.0
        p_parent = board.post(
            kind="attract",
            scope="fractalpus/comms",
            summary="Use envelope helpers",
            tags=("comms", "pattern"),
            created_at=t0,
            ttl_seconds=600.0,
        )
        p_child = board.post(
            kind="repel",
            scope="fractalpus/comms/router",
            summary="Avoid blocking calls in router",
            tags=("comms", "hazard"),
            created_at=t0,
            ttl_seconds=600.0,
        )
        p_exp = board.post(
            kind="claim",
            scope="fractalpus/infra",
            summary="Short lived claim",
            created_at=t0,
            ttl_seconds=10.0,
        )

        fetched = board.get(p_parent.pheromone_id)
        assert fetched is not None
        assert fetched.summary == "Use envelope helpers"

        hits = board.recall("fractalpus/comms/router", now=t0 + 1.0)
        hit_ids = {h.pheromone_id for h in hits}
        assert p_parent.pheromone_id in hit_ids
        assert p_child.pheromone_id in hit_ids

        hazard_hits = board.recall("fractalpus/comms", kind="repel", tags=("hazard",), now=t0 + 1.0)
        assert p_child.pheromone_id in {h.pheromone_id for h in hazard_hits}

        reinforced = board.reinforce(p_parent.pheromone_id, now=t0 + 5.0)
        assert reinforced is not None
        assert reinforced.access_count >= 1

        assert board.supersede(p_child.pheromone_id, new_id="replacement-id") is True
        after_sup = board.recall("fractalpus/comms/router", now=t0 + 6.0)
        assert p_child.pheromone_id not in {h.pheromone_id for h in after_sup}

        snapshot_path = board.export_snapshot(now=t0 + 6.0)
        assert snapshot_path.is_file()
        snap_data = json.loads(snapshot_path.read_text(encoding="utf-8"))
        assert snap_data["count"] >= 1

        digest = board.digest_for_agent("fractalpus/comms", use_jev=False, now=t0 + 6.0)
        assert digest["count"] >= 1
        assert digest["digest_mode"] == "deterministic_fallback"

        removed = board.sweep_expired(now=t0 + 20.0)
        assert removed >= 2
        assert board.get(p_exp.pheromone_id) is None

        _assert_paired_ledger_contract(ops_dir, "fractalpus.stigmergic_board.board", "post")
        _assert_paired_ledger_contract(ops_dir, "fractalpus.stigmergic_board.board", "get")
        _assert_paired_ledger_contract(ops_dir, "fractalpus.stigmergic_board.board", "recall")
        _assert_paired_ledger_contract(ops_dir, "fractalpus.stigmergic_board.board", "reinforce")
        _assert_paired_ledger_contract(ops_dir, "fractalpus.stigmergic_board.board", "supersede")
        _assert_paired_ledger_contract(ops_dir, "fractalpus.stigmergic_board.board", "export_snapshot")
        _assert_paired_ledger_contract(ops_dir, "fractalpus.stigmergic_board.board", "digest_for_agent")
        _assert_paired_ledger_contract(ops_dir, "fractalpus.stigmergic_board.board", "sweep_expired")
    finally:
        board.close()


def test_stigmergic_board_pheromone_decay_and_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = _setup_ops_dir(tmp_path, monkeypatch)

    assert "repel" in VALID_PHEROMONE_KINDS
    assert normalize_scope("  fractalpus\\comms//router/ ") == "fractalpus/comms/router"

    t0 = 1_700_000_000.0
    ph = Pheromone.create(
        kind="attract",
        scope="fractalpus/infra",
        summary="Cache lookup optimization",
        tags=("perf", "perf"),
        created_at=t0,
        ttl_seconds=1000.0,
        strength=1.0,
    )
    assert ph.tags == ("perf",)
    assert ph.effective_strength(t0) == pytest.approx(1.0)
    decayed = ph.effective_strength(t0 + 500.0)
    assert 0.0 < decayed < 1.0

    reinforced = ph.reinforce(now=t0 + 100.0)
    assert reinforced.access_count > ph.access_count
    assert reinforced.effective_strength(t0 + 500.0) > decayed

    superseded = ph.supersede("ph-next")
    assert superseded.effective_strength(t0 + 10.0) == 0.0
    assert ph.effective_strength(t0 + 1500.0) == 0.0

    rebuilt = Pheromone.from_dict(ph.to_dict(now=t0 + 10.0))
    assert rebuilt.pheromone_id == ph.pheromone_id
    assert rebuilt.scope == ph.scope

    with pytest.raises(ValueError):
        Pheromone.create(kind="invalid", scope="a/b", summary="bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Pheromone.create(kind="claim", scope="a/b", summary="bad", strength=float("nan"))

    _assert_paired_ledger_contract(ops_dir, "fractalpus.stigmergic_board.pheromone", "normalize_scope")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.stigmergic_board.pheromone", "create")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.stigmergic_board.pheromone", "effective_strength")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.stigmergic_board.pheromone", "reinforce")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.stigmergic_board.pheromone", "supersede")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.stigmergic_board.pheromone", "from_dict")


def test_stigmergic_board_privacy_guards_and_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = _setup_ops_dir(tmp_path, monkeypatch)

    fake_gh = "ghp_" + "1234567890abcdefghij1234"
    # Clean and blocked validations in the same ops_dir must emit distinct receipts
    validate_no_secrets("clean discovery summary")
    with pytest.raises(PrivacyViolationError):
        validate_no_secrets(f"token leaked: {fake_gh}")

    win_home = "C:\\" + "Users\\" + "alice"
    linux_home = "/" + "home/" + "bob"
    raw_text = (
        f"See {win_home}\\secret\\notes.txt and {linux_home}/work plus "
        f"Bearer abcdefghijklmnop {fake_gh} and ProjectOmega"
    )
    sanitized = sanitize_public_text(raw_text, private_terms=("ProjectOmega",))
    assert "alice" not in sanitized
    assert "bob" not in sanitized
    assert fake_gh not in sanitized
    assert "ProjectOmega" not in sanitized
    assert "<USER_HOME>" in sanitized
    assert "<REDACTED_SECRET>" in sanitized
    assert "<REDACTED_TERM>" in sanitized

    with pytest.raises(LeakageError):
        sanitize_public_text(f"secret {fake_gh}", strict=True)

    _assert_paired_ledger_contract(ops_dir, "fractalpus.stigmergic_board.privacy", "validate_no_secrets")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.stigmergic_board.privacy", "sanitize_public_text")

    validate_eff_events = [
        ev
        for ev in _events_for_organ(
            ops_dir, "fractalpus.stigmergic_board.privacy", "validate_no_secrets"
        )
        if ev.get("event_type") == "effective"
    ]
    validate_afters = {
        str(ev["detail"]["decision_effect"]["behavioral_delta"]["after"])
        for ev in validate_eff_events
    }
    validate_receipts = {
        str(ev["detail"]["decision_effect"]["behavioral_delta"]["receipt_id"])
        for ev in validate_eff_events
    }
    assert any(after.startswith("validated_clean:") for after in validate_afters), validate_afters
    assert any(after.startswith("blocked:") for after in validate_afters), validate_afters
    assert any(r.startswith("validate_ok:") for r in validate_receipts), validate_receipts
    assert any(r.startswith("validate_block:") for r in validate_receipts), validate_receipts


# ---------------------------------------------------------------------------
# 3. fractalpus.infra
# ---------------------------------------------------------------------------


def test_infra_card_hints_crud_and_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = _setup_ops_dir(tmp_path, monkeypatch)
    hints_file = tmp_path / "cache" / "card_hints.json"
    monkeypatch.setenv(CARD_HINTS_PATH_ENV, str(hints_file))
    monkeypatch.delenv(CARD_HINTS_MAX_BYTES_ENV, raising=False)

    assert resolve_card_hints_path() == hints_file

    target = register_card_hint(
        conversation_id="cid-alpha",
        card_path=tmp_path / "alpha.json",
        level="L1",
        role="lead",
    )
    assert target == hints_file
    hit = lookup_card_hint("cid-alpha")
    assert hit is not None
    assert hit["role"] == "lead"
    assert lookup_card_hint("cid-missing") is None

    removed = prune_card_hints(["cid-alpha"])
    assert removed >= 1
    assert lookup_card_hint("cid-alpha") is None

    _assert_paired_ledger_contract(ops_dir, "fractalpus.infra.card_hints", "register_card_hint")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.infra.card_hints", "lookup_card_hint")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.infra.card_hints", "prune_card_hints")


def test_infra_card_hints_zero_invented_cap_and_byte_budget_eviction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_ops_dir(tmp_path, monkeypatch)
    hints_file = tmp_path / "cache" / "card_hints.json"
    hints_file.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv(CARD_HINTS_PATH_ENV, str(hints_file))
    monkeypatch.delenv(CARD_HINTS_MAX_BYTES_ENV, raising=False)
    monkeypatch.delenv(CARD_HINTS_MAX_ENTRIES_ENV, raising=False)

    # 1. Default FIFO eviction preserves backward-compatible 2000-entry window
    fifo_file = tmp_path / "cache" / "card_hints_fifo.json"
    fifo_seed: dict[str, dict[str, Any]] = {}
    for idx in range(2000):
        cid = f"fifo-{idx:04d}"
        fifo_seed[cid] = {
            "conversation_id": cid,
            "card_path": str(tmp_path / f"{cid}.json"),
            "updated_utc": f"2026-01-01T00:{idx // 60:02d}:{idx % 60:02d}+00:00",
        }
    fifo_file.write_text(json.dumps(fifo_seed, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    register_card_hint(
        conversation_id="fifo-newest",
        card_path=tmp_path / "fifo-newest.json",
        hints_path=fifo_file,
    )
    fifo_loaded = json.loads(fifo_file.read_text(encoding="utf-8"))
    assert len(fifo_loaded) == len(fifo_seed)
    assert "fifo-newest" in fifo_loaded
    assert "fifo-0000" not in fifo_loaded

    # 2. Unbounded override via FRACTALPUS_CARD_HINTS_MAX_ENTRIES=0 disables entry eviction
    monkeypatch.setenv(CARD_HINTS_MAX_ENTRIES_ENV, "0")
    seed_count = 2045
    extra_count = 5
    total_entries = seed_count + extra_count
    seeded: dict[str, dict[str, Any]] = {}
    for idx in range(seed_count):
        cid = f"cid-{idx:04d}"
        seeded[cid] = {
            "conversation_id": cid,
            "card_path": str(tmp_path / f"{cid}.json"),
            "level": "L2",
            "role": "worker",
            "shifts_dir": "",
            "output_dir": "",
            "workspace_root": "",
            "no_central_index": False,
            "updated_utc": f"2026-01-01T00:{(idx // 60) % 60:02d}:{idx % 60:02d}+00:00",
        }
    hints_file.write_text(json.dumps(seeded, sort_keys=True, separators=(",", ":")), encoding="utf-8")

    for idx in range(seed_count, total_entries):
        cid = f"cid-{idx:04d}"
        register_card_hint(
            conversation_id=cid,
            card_path=tmp_path / f"{cid}.json",
            level="L2",
            role="worker",
        )

    loaded = json.loads(hints_file.read_text(encoding="utf-8"))
    assert len(loaded) >= total_entries
    assert "cid-0000" in loaded
    assert f"cid-{total_entries - 1:04d}" in loaded

    # Explicit byte budget evicts oldest entries while preserving the newly registered entry
    budget_file = tmp_path / "cache" / "card_hints_budget.json"
    monkeypatch.setenv(CARD_HINTS_PATH_ENV, str(budget_file))
    register_card_hint(conversation_id="old-1", card_path=tmp_path / "o1.json", level="L2", role="w")
    one_entry_size = budget_file.stat().st_size
    monkeypatch.setenv(CARD_HINTS_MAX_BYTES_ENV, str(one_entry_size + 40))

    register_card_hint(conversation_id="mid-2", card_path=tmp_path / "m2.json", level="L2", role="w")
    register_card_hint(conversation_id="new-3", card_path=tmp_path / "n3.json", level="L2", role="w")

    bounded = json.loads(budget_file.read_text(encoding="utf-8"))
    assert "old-1" not in bounded
    assert "new-3" in bounded


def test_infra_resilience_circuit_breaker_and_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = _setup_ops_dir(tmp_path, monkeypatch)

    assert classify_error(TimeoutError("timeout")) == ErrorClass.TRANSIENT
    assert classify_error(ConnectionError("reset")) == ErrorClass.TRANSIENT
    assert classify_error(status_code=408) == ErrorClass.TRANSIENT
    assert classify_error(status_code=503) == ErrorClass.TRANSIENT
    assert classify_error(status_code=429) == ErrorClass.RATE_LIMIT
    assert classify_error(RuntimeError("rate limit exceeded")) == ErrorClass.RATE_LIMIT
    assert classify_error(status_code=401) == ErrorClass.PERMANENT
    assert classify_error(status_code=403) == ErrorClass.PERMANENT
    assert classify_error(RuntimeError("insufficient_quota billing")) == ErrorClass.PERMANENT

    provider_cfg = CircuitConfig.for_provider(failure_threshold=2, timeout_s=10.0)
    assert provider_cfg.failure_threshold == 2
    op_cfg = CircuitConfig.for_operation(failure_threshold=2, timeout_s=10.0)

    now_val = [100.0]
    registry = CircuitRegistry(clock=lambda: now_val[0])
    breaker = registry.register("svc", op_cfg)

    # Transient failures open circuit, then HALF_OPEN probe recovers to CLOSED
    with pytest.raises(TimeoutError):
        breaker.call(lambda: (_ for _ in ()).throw(TimeoutError("blip 1")))
    with pytest.raises(TimeoutError):
        with breaker.guard():
            raise TimeoutError("blip 2")

    assert breaker.state() == CircuitState.OPEN
    with pytest.raises(CircuitOpenError):
        breaker.acquire()

    now_val[0] += 15.0
    permit = breaker.acquire()
    assert permit.state_at_acquire == CircuitState.HALF_OPEN
    breaker.record_success(permit=permit)
    assert breaker.state() == CircuitState.CLOSED

    # Rate limit enforces cooldown without marking permanently failed
    breaker.record_failure(ErrorClass.RATE_LIMIT, key="k-rl", retry_after_s=5.0)
    assert breaker.is_permanently_failed(key="k-rl") is False
    with pytest.raises(CircuitOpenError) as rl_err:
        breaker.acquire(key="k-rl")
    assert rl_err.value.permanently_failed is False
    now_val[0] += 10.0
    assert breaker.acquire(key="k-rl").state_at_acquire == CircuitState.CLOSED

    # Permanent failure quarantines only the affected key until explicit reset
    breaker.record_failure(ErrorClass.PERMANENT, key="k-bad")
    assert breaker.is_permanently_failed(key="k-bad") is True
    assert breaker.is_permanently_failed(key="k-good") is False
    with pytest.raises(CircuitOpenError) as perm_err:
        breaker.acquire(key="k-bad")
    assert perm_err.value.permanently_failed is True
    breaker.reset(key="k-bad")
    assert breaker.is_permanently_failed(key="k-bad") is False

    # No-op calls must emit effective=False (invoked-only, changed=False)
    registry.reset("absent_circuit", key="missing")
    registry.record_success("pristine")

    _assert_paired_ledger_contract(ops_dir, "fractalpus.infra.resilience", "classify_error")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.infra.resilience", "register_circuit")
    acquire_events = _events_for_organ(ops_dir, "fractalpus.infra.resilience", "acquire_permit")
    assert acquire_events, "expected acquire_permit events"
    assert not any(ev.get("event_type") == "effective" for ev in acquire_events), (
        f"plumbing acquire_permit must not earn effective credit: {acquire_events}"
    )
    plumbing_acquires = [
        ev
        for ev in acquire_events
        if isinstance(ev.get("detail"), dict) and ev["detail"].get("plumbing") is True
    ]
    assert plumbing_acquires, f"expected plumbing acquire_permit events, got {acquire_events}"
    for ev in plumbing_acquires:
        assert ev.get("event_type") == "invoked"
        assert ev.get("provenance") == "live_execution"
        detail = ev["detail"]
        assert detail.get("operational_credit") == 0.0
        assert "plumbing_receipt_cannot_earn_credit" in (detail.get("gate_failures") or [])
        effect = detail.get("decision_effect")
        assert isinstance(effect, dict)
        assert effect.get("claimed_state") == "INVOKED"
        assert effect.get("behavioral_delta", {}).get("changed") is False
    _assert_paired_ledger_contract(ops_dir, "fractalpus.infra.resilience", "record_failure")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.infra.resilience", "record_success")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.infra.resilience", "reset_circuit")
    _assert_noop_invoked_only(
        ops_dir, "fractalpus.infra.resilience", "reset_circuit", circuit="absent_circuit"
    )
    _assert_noop_invoked_only(
        ops_dir, "fractalpus.infra.resilience", "record_success", circuit="pristine"
    )


def test_infra_volume_pool_discovery_selection_paths_and_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = _setup_ops_dir(tmp_path, monkeypatch)
    gib = 1024**3

    def _fake_usage(path: str | Path) -> tuple[int, int, int]:
        del path
        return (500 * gib, 300 * gib, 200 * gib)

    discovered = discover_local_volumes(
        platform_name="linux",
        disk_usage_fn=_fake_usage,
        extra_roots=[tmp_path],
        probe_writable=True,
    )
    assert discovered
    assert any(v.free_bytes > 0 for v in discovered)

    small_vol = VolumeInfo(
        root="C:\\",
        writable_base="C:\\pool",
        total_bytes=200 * gib,
        used_bytes=190 * gib,
        free_bytes=10 * gib,
        free_gb=10.0,
        device_id="dev-c",
    )
    big_vol = VolumeInfo(
        root="D:\\",
        writable_base="D:\\pool",
        total_bytes=1000 * gib,
        used_bytes=500 * gib,
        free_bytes=500 * gib,
        free_gb=500.0,
        device_id="dev-d",
    )

    spill = select_best_volume(
        "C:\\repo",
        headroom_gb=25.0,
        volumes=[small_vol, big_vol],
        env={},
        platform_name="win32",
    )
    assert spill["spilled_over"] is True
    assert spill["reason"] == "headroom_spillover"
    assert spill["selected_volume"] == "D:\\"

    healthy = select_best_volume(
        "D:\\repo",
        headroom_gb=25.0,
        volumes=[small_vol, big_vol],
        env={},
        platform_name="win32",
    )
    assert healthy["spilled_over"] is False
    assert healthy["reason"] == "primary_healthy"

    override = select_best_volume(
        "C:\\repo",
        volumes=[small_vol, big_vol],
        env={POOL_ROOT_OVERRIDE_ENV: "D:\\custom-pool"},
        platform_name="win32",
    )
    assert override["reason"] == "env_override"
    assert override["selected_writable_base"] == "D:\\custom-pool"

    win_paths = build_pool_paths(
        "D:\\Fractalpus",
        selected_base="D:\\pool",
        worker_id="lane alpha/1",
        env={},
    )
    assert "fractalpus-worktrees" in win_paths["worktree_root"]
    assert "FRACTALPUS_BLOOD_DB" in win_paths["env_vars"]
    assert "$env:FRACTALPUS_WORKTREE_ROOT" in win_paths["shell_exports"]["powershell"]
    assert "export FRACTALPUS_WORKTREE_ROOT=" in win_paths["shell_exports"]["bash"]

    with pytest.raises(ValueError):
        build_pool_paths("D:\\Fractalpus", selected_base="C:relative", worker_id="w1", env={})

    _assert_paired_ledger_contract(ops_dir, "fractalpus.infra.volume_pool", "discover_local_volumes")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.infra.volume_pool", "select_best_volume")
    _assert_paired_ledger_contract(ops_dir, "fractalpus.infra.volume_pool", "build_pool_paths")
