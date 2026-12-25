"""Comprehensive real-behavior test suite for Exorcism E7 Core Comms v2."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

import pytest

from fractalpus.bus import discover_bus_commands, register_all_bus_commands
from fractalpus.bus_cells import register_all_bus_cell_commands
from fractalpus.comms import (
    PR_URL_RE,
    handle_auto_push_event,
    handle_event,
    handle_post_tool_or_stop,
)
from fractalpus.comms.coalescer import DigestCoalescer, append_digest, flush_digest, list_pending_digests
from fractalpus.comms.directory import (
    drain_inbox,
    drain_inbox_for_session_start,
    list_inbox,
    load_directory,
    rebind_logical_role,
    register_entry,
    resolve_address,
    spool_to_inbox,
    subscribe_topic,
    unregister_entry,
    unsubscribe_topic,
)
from fractalpus.comms.envelope import (
    DEFAULT_PRIORITY_BY_KIND,
    CommsEnvelopeV1,
    EnvelopeKind,
    make_envelope,
    redact_payload,
)
from fractalpus.comms.router import route_envelope, send_comms_message
from fractalpus.mcp_server.comms_tools import (
    COMMS_TOOL_SPECS,
    call_comms_tool,
    list_comms_tools,
)
from fractalpus.mcp_server.tools import MCPToolError

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_recording_transport(
    *,
    fail_cids: set[str] | None = None,
) -> tuple[list[dict[str, object]], object]:
    """Return (delivered_records, transport_callable) for deterministic routing tests."""
    delivered: list[dict[str, object]] = []
    failing = fail_cids or set()

    def _transport(cid: str, text: str, envelope: CommsEnvelopeV1) -> dict[str, object]:
        if cid in failing:
            return {"ok": False, "transport": "simulated_offline", "error": f"offline:{cid}"}
        delivered.append(
            {
                "cid": cid,
                "text": text,
                "kind": envelope.kind.value,
                "priority": envelope.priority.value,
                "to": envelope.to,
                "envelope_id": envelope.envelope_id,
                "payload": envelope.payload,
            }
        )
        return {"ok": True, "transport": "in_memory_test", "cid": cid}

    return delivered, _transport


# ---------------------------------------------------------------------------
# 1. Directory, Logical Addressing, Shift-Rotation Rebind & Durable Inbox
# ---------------------------------------------------------------------------


def test_directory_logical_addressing_topics_globs_and_uuid(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    l0_cid = str(uuid.uuid4())
    cos_cid = str(uuid.uuid4())
    l1_cid = str(uuid.uuid4())
    worker_cid = str(uuid.uuid4())
    card_worker_cid = str(uuid.uuid4())
    raw_uuid = str(uuid.uuid4())

    register_entry("@l0", l0_cid, role="l0", level="L0", slot="l0-main", ops_dir=ops_dir)
    register_entry(
        "@cos",
        cos_cid,
        role="chief_of_staff",
        level="L1",
        slot="cos-main",
        topics=["#pr-ready", "#wave-complete"],
        ops_dir=ops_dir,
    )
    register_entry(
        "@lane:l1-comms",
        l1_cid,
        role="domain_lead",
        level="L1",
        slot="l1-comms",
        parent_cid=l0_cid,
        owned_globs=["fractalpus/comms/**"],
        topics=["#contract-change", "#blocker"],
        ops_dir=ops_dir,
    )
    register_entry(
        "@lane:e7-builder",
        worker_cid,
        role="builder",
        level="L3",
        slot="e7-builder",
        parent_cid=l1_cid,
        owned_globs=["fractalpus/bus/send.py"],
        ops_dir=ops_dir,
    )
    subscribe_topic("#custom-alerts", "@lane:l1-comms", ops_dir=ops_dir)

    # Shift card providing an additional worker + parent relationship + owned_globs
    (shifts_dir / "card-worker.json").write_text(
        json.dumps(
            {
                "conversation_id": card_worker_cid,
                "role": "verifier",
                "slot": "e7-verifier",
                "parent_conversation_id": l1_cid,
                "owned_globs": ["hooks/_stop_push_hook.py"],
            }
        ),
        encoding="utf-8",
    )

    assert {r["conversation_id"] for r in resolve_address("@l0", ops_dir=ops_dir)} == {l0_cid}
    assert {r["conversation_id"] for r in resolve_address("@cos", ops_dir=ops_dir)} == {cos_cid}
    assert {
        r["conversation_id"] for r in resolve_address("@parent", sender_cid=worker_cid, ops_dir=ops_dir)
    } == {l1_cid}
    assert {
        r["conversation_id"]
        for r in resolve_address("@parent", sender_cid=card_worker_cid, ops_dir=ops_dir)
    } == {l1_cid}
    assert {r["conversation_id"] for r in resolve_address("@lane:e7-builder", ops_dir=ops_dir)} == {
        worker_cid
    }
    assert {r["conversation_id"] for r in resolve_address("@lane:e7-verifier", ops_dir=ops_dir)} == {
        card_worker_cid
    }
    assert {r["conversation_id"] for r in resolve_address("@role:verifier", ops_dir=ops_dir)} == {
        card_worker_cid
    }
    assert {
        r["conversation_id"]
        for r in resolve_address("@owner:fractalpus/comms/router.py", ops_dir=ops_dir)
    } == {l1_cid}
    assert {
        r["conversation_id"]
        for r in resolve_address("@owner:hooks/_stop_push_hook.py", ops_dir=ops_dir)
    } == {card_worker_cid}

    assert {r["conversation_id"] for r in resolve_address("#pr-ready", ops_dir=ops_dir)} == {cos_cid}
    assert {r["conversation_id"] for r in resolve_address("#contract-change", ops_dir=ops_dir)} == {
        l1_cid
    }
    assert {r["conversation_id"] for r in resolve_address("#blocker", ops_dir=ops_dir)} == {l1_cid}
    assert {r["conversation_id"] for r in resolve_address("#wave-complete", ops_dir=ops_dir)} == {
        cos_cid
    }
    assert {r["conversation_id"] for r in resolve_address("#custom-alerts", ops_dir=ops_dir)} == {
        l1_cid
    }

    raw_resolved = resolve_address(raw_uuid, ops_dir=ops_dir)
    assert len(raw_resolved) == 1
    assert raw_resolved[0]["conversation_id"] == raw_uuid
    assert raw_resolved[0]["source"] == "raw_uuid"

    unsubscribe_topic("#custom-alerts", "@lane:l1-comms", ops_dir=ops_dir)
    assert resolve_address("#custom-alerts", ops_dir=ops_dir) == []

    unreg = unregister_entry("@lane:e7-builder", ops_dir=ops_dir)
    assert "@lane:e7-builder" in unreg["removed"]
    assert resolve_address("@lane:e7-builder", ops_dir=ops_dir) == []


def test_shift_rotation_rebind_and_durable_inbox_zero_loss_zero_dupes(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    old_l0 = str(uuid.uuid4())
    new_l0 = str(uuid.uuid4())

    register_entry(
        "@l0",
        old_l0,
        role="l0",
        level="L0",
        slot="l0-shift-1",
        topics=["#wave-complete"],
        ops_dir=ops_dir,
    )

    rebound = rebind_logical_role("@l0", new_l0, old_cid=old_l0, ops_dir=ops_dir)
    assert rebound["conversation_id"] == new_l0
    assert old_l0 in rebound["previous_cids"]
    assert "#wave-complete" in rebound["topics"]

    directory = load_directory(ops_dir)
    assert directory["entries"]["@l0"]["conversation_id"] == new_l0
    assert "@l0" in directory["topics"]["#wave-complete"]
    assert {r["conversation_id"] for r in resolve_address("@l0", ops_dir=ops_dir)} == {new_l0}
    assert {r["conversation_id"] for r in resolve_address("#wave-complete", ops_dir=ops_dir)} == {
        new_l0
    }

    # Spool envelopes across logical role, slot, and direct cid queues
    env_role = make_envelope("@l0", EnvelopeKind.HANDOFF, message="Shift handoff note")
    env_cid = make_envelope(new_l0, EnvelopeKind.BLOCKED, message="Direct blocker for new L0")
    env_slot = make_envelope("@lane:l0-shift-1", EnvelopeKind.PROGRESS, message="Slot update")

    r1 = spool_to_inbox("@l0", env_role, ops_dir=ops_dir)
    r1_dup = spool_to_inbox("@l0", env_role, ops_dir=ops_dir)
    r2 = spool_to_inbox(new_l0, env_cid, ops_dir=ops_dir)
    r3 = spool_to_inbox("@lane:l0-shift-1", env_slot, ops_dir=ops_dir)

    assert r1["spooled"] is True and r1["duplicate"] is False
    assert r1_dup["spooled"] is False and r1_dup["duplicate"] is True
    assert r2["spooled"] is True and r3["spooled"] is True

    # Listed before drain
    listed = list_inbox(["@l0", new_l0, "@lane:l0-shift-1"], ops_dir=ops_dir)
    assert {item["idempotency_key"] for item in listed} == {
        env_role.idempotency_key,
        env_cid.idempotency_key,
        env_slot.idempotency_key,
    }

    # Atomic session-start drain claims all three with zero loss
    drained = drain_inbox_for_session_start(
        new_l0,
        role="l0",
        slot="l0-shift-1",
        level="L0",
        ops_dir=ops_dir,
    )
    assert drained["drained_count"] == 3
    assert {env["idempotency_key"] for env in drained["envelopes"]} == {
        env_role.idempotency_key,
        env_cid.idempotency_key,
        env_slot.idempotency_key,
    }
    assert "Shift handoff note" in drained["rendered_summary"]
    assert "Direct blocker for new L0" in drained["rendered_summary"]

    # Repeated drain yields zero duplicates
    drained_again = drain_inbox_for_session_start(
        new_l0,
        role="l0",
        slot="l0-shift-1",
        level="L0",
        ops_dir=ops_dir,
    )
    assert drained_again["drained_count"] == 0
    assert drained_again["envelopes"] == []
    assert drain_inbox(["@l0", new_l0, "@lane:l0-shift-1"], ops_dir=ops_dir) == []


# ---------------------------------------------------------------------------
# 2. Typed Priority Envelopes & Secret Redaction
# ---------------------------------------------------------------------------


def test_envelope_validation_defaults_roundtrip_and_render() -> None:
    for kind, expected_priority in DEFAULT_PRIORITY_BY_KIND.items():
        env = make_envelope("@l0", kind, message=f"msg-{kind.value}")
        assert env.priority == expected_priority

    env1 = make_envelope(
        "@cos",
        "pr_ready",
        message="PR #2260 ready",
        payload={"pr_number": 2260, "branch": "feat/exorcism-e7-push-comms-v2"},
        sender_cid="cid-123",
        sender_role="builder",
        sender_slot="e7-builder",
        correlation_id="corr-e7",
        ttl_s=600,
    )
    env2 = make_envelope(
        "@cos",
        EnvelopeKind.PR_READY,
        message="PR #2260 ready",
        payload={"branch": "feat/exorcism-e7-push-comms-v2", "pr_number": 2260},
        sender_cid="cid-123",
        sender_role="builder",
        sender_slot="e7-builder",
        correlation_id="corr-e7",
        ttl_s=600,
    )
    assert env1.idempotency_key == env2.idempotency_key

    serialized = env1.to_dict()
    restored = CommsEnvelopeV1.from_dict(serialized)
    assert restored.to_dict() == serialized

    rendered = env1.render_push_text()
    assert "[COMMS:NORMAL:PR_READY]" in rendered
    assert "to=@cos" in rendered
    assert "PR #2260 ready" in rendered

    with pytest.raises(ValueError):
        make_envelope("", EnvelopeKind.DONE)
    with pytest.raises(ValueError):
        make_envelope("@l0", "NOT_A_REAL_KIND")
    with pytest.raises(ValueError):
        make_envelope("@l0", EnvelopeKind.DONE, ttl_s=0)


def test_secret_redaction_across_envelopes_directory_inbox_and_silence(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    gh_secret = "ghp_" + "1234567890abcdef1234567890abcdef1234"
    sk_secret = "sk-proj-" + "SecretKeyValue9876543210abcdef"
    bearer_secret = "Bearer " + "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.supersecret"
    pwd_secret = "password=" + "SuperSecretPassword99!"
    pem_secret = (
        "-----BEGIN " + "PRIVATE KEY-----\n"
        "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcw\n"
        "-----END " + "PRIVATE KEY-----"
    )
    all_secrets = [gh_secret, sk_secret, "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.supersecret", "SuperSecretPassword99!", "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcw"]

    env = make_envelope(
        "@cos",
        EnvelopeKind.BLOCKED,
        message=f"Failed auth with {gh_secret} and {bearer_secret} and {pwd_secret}",
        payload={
            "api_key": sk_secret,
            "nested": {
                "notes": [f"key={sk_secret}", pem_secret],
                "password": "SuperSecretPassword99!",
            },
        },
    )
    serialized_str = json.dumps(env.to_dict()) + "\n" + env.render_push_text()
    for secret in all_secrets:
        assert secret not in serialized_str

    redacted_nested = redact_payload({"list": [gh_secret, {"secret_token": sk_secret}]})
    assert gh_secret not in json.dumps(redacted_nested)
    assert sk_secret not in json.dumps(redacted_nested)

    # Directory entry redaction on disk
    register_entry(
        "@lane:secret-test",
        str(uuid.uuid4()),
        slot=f"slot-{gh_secret}",
        role="builder",
        ops_dir=ops_dir,
    )
    # Inbox spool redaction on disk
    spool_to_inbox("@cos", env, ops_dir=ops_dir, reason=f"failed with {sk_secret}")
    # Silence marker redaction on disk
    handle_auto_push_event(
        {
            "hook_event_name": "Stop",
            "conversation_id": "cid-stop-secret",
            "cwd": str(tmp_path / f"dir-{gh_secret}"),
        },
        ops_dir=ops_dir,
    )

    # Scan every persisted file under ops_dir: raw secrets must NEVER appear on disk
    persisted_files = [p for p in ops_dir.rglob("*") if p.is_file()]
    assert persisted_files
    for file_path in persisted_files:
        content = file_path.read_text(encoding="utf-8", errors="ignore")
        for secret in all_secrets:
            assert secret not in content, f"Raw secret leaked in {file_path}"


# ---------------------------------------------------------------------------
# 3. Priority Routing & Smart Wake Coalescer
# ---------------------------------------------------------------------------


def test_urgent_routing_live_and_offline_spool(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    l0_cid = str(uuid.uuid4())
    offline_cid = str(uuid.uuid4())
    register_entry("@l0", l0_cid, role="l0", level="L0", ops_dir=ops_dir)
    register_entry("@lane:offline", offline_cid, role="builder", level="L3", ops_dir=ops_dir)

    delivered, transport = _make_recording_transport(fail_cids={offline_cid})

    urgent_kinds = (
        EnvelopeKind.BLOCKED,
        EnvelopeKind.GLOB_REQUEST,
        EnvelopeKind.CONTRACT_CHANGE,
        EnvelopeKind.HEARTBEAT_ALERT,
        EnvelopeKind.HANDOFF,
    )
    for kind in urgent_kinds:
        res = send_comms_message(
            "@l0",
            kind,
            message=f"urgent-{kind.value}",
            ops_dir=ops_dir,
            transport=transport,
        )
        assert res["delivery_state"] == "pushed_live"
        assert res["woke_l0"] is True

    assert {d["kind"] for d in delivered} == {k.value for k in urgent_kinds}

    # Offline target spools to durable inbox
    offline_res = send_comms_message(
        "@lane:offline",
        EnvelopeKind.BLOCKED,
        message="Need help while offline",
        ops_dir=ops_dir,
        transport=transport,
    )
    assert offline_res["delivery_state"] == "spooled_inbox"
    assert offline_res["spooled_count"] == 1
    spooled = list_inbox(offline_cid, ops_dir=ops_dir)
    assert len(spooled) == 1
    assert spooled[0]["envelope"]["message"] == "Need help while offline"


def test_pr_ready_routes_to_cos_without_waking_l0_and_fail_open_fallback(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    l0_cid = str(uuid.uuid4())
    cos_cid = str(uuid.uuid4())
    register_entry("@l0", l0_cid, role="l0", level="L0", ops_dir=ops_dir)
    register_entry(
        "@cos",
        cos_cid,
        role="chief_of_staff",
        level="L1",
        topics=["#pr-ready"],
        ops_dir=ops_dir,
    )

    delivered, transport = _make_recording_transport()
    res = send_comms_message(
        "#pr-ready",
        EnvelopeKind.PR_READY,
        message="PR #2260 ready",
        ops_dir=ops_dir,
        transport=transport,
    )
    assert res["delivery_state"] == "pushed_live"
    assert res["woke_l0"] is False
    assert res["fallback_to_l0"] is False
    assert [d["cid"] for d in delivered] == [cos_cid]

    # Remove @cos so zero non-@l0 #pr-ready subscribers exist -> fail-open fallback to @l0
    unregister_entry("@cos", ops_dir=ops_dir)
    delivered.clear()

    fallback_res = send_comms_message(
        "#pr-ready",
        EnvelopeKind.PR_READY,
        message="PR #2261 orphaned without CoS",
        ops_dir=ops_dir,
        transport=transport,
    )
    assert fallback_res["delivery_state"] == "pushed_live"
    assert fallback_res["fallback_to_l0"] is True
    assert fallback_res["woke_l0"] is True
    assert [d["cid"] for d in delivered] == [l0_cid]


def test_digest_coalescing_dedup_milestone_and_wave_complete_flush(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    l0_cid = str(uuid.uuid4())
    register_entry("@l0", l0_cid, role="l0", level="L0", ops_dir=ops_dir)
    delivered, transport = _make_recording_transport()

    # Coalesce 2 ticks + 1 duplicate tick (batch size 3) -> ZERO @l0 wakes
    tick1 = make_envelope("@l0", EnvelopeKind.PROGRESS, message="tick 1")
    r1 = route_envelope(tick1, ops_dir=ops_dir, transport=transport, milestone_batch_size=3)
    r1_dup = route_envelope(tick1, ops_dir=ops_dir, transport=transport, milestone_batch_size=3)
    tick2 = make_envelope("@l0", EnvelopeKind.MERGED, message="PR #101 merged")
    r2 = route_envelope(tick2, ops_dir=ops_dir, transport=transport, milestone_batch_size=3)

    assert r1["delivery_state"] == "coalesced_digest" and r1["woke_l0"] is False
    assert r1_dup["coalesced"]["duplicate"] is True and r1_dup["woke_l0"] is False
    assert r2["delivery_state"] == "coalesced_digest" and r2["woke_l0"] is False
    assert delivered == []
    assert len(list_pending_digests(ops_dir=ops_dir)) == 2
    assert (ops_dir / "comms_digest_blackboard.jsonl").is_file()

    # 3rd unique tick hits milestone_batch_size=3 -> flushes ONE coalesced DIGEST to @l0
    tick3 = make_envelope("@l0", EnvelopeKind.PROGRESS, message="tick 3 milestone")
    r3 = route_envelope(tick3, ops_dir=ops_dir, transport=transport, milestone_batch_size=3)
    assert r3["delivery_state"] == "pushed_live"
    assert r3["woke_l0"] is True
    assert len(delivered) == 1
    assert delivered[0]["cid"] == l0_cid
    assert delivered[0]["kind"] == EnvelopeKind.DIGEST.value
    assert delivered[0]["payload"]["count"] == 3
    assert list_pending_digests(ops_dir=ops_dir) == []

    # wave_complete=True flushes immediately even below batch size
    delivered.clear()
    wave_env = make_envelope("@l0", EnvelopeKind.MERGED, message="Final PR merged")
    r_wave = route_envelope(
        wave_env,
        ops_dir=ops_dir,
        transport=transport,
        wave_complete=True,
        milestone_batch_size=10,
    )
    assert r_wave["delivery_state"] == "pushed_live"
    assert r_wave["woke_l0"] is True
    assert len(delivered) == 1
    assert delivered[0]["payload"]["reason"] == "wave_complete"

    # Direct coalescer API sanity
    coalescer = DigestCoalescer(ops_dir=ops_dir, milestone_batch_size=4)
    append_res = append_digest(
        make_envelope("@l0", EnvelopeKind.DIGEST, message="manual digest"),
        ops_dir=ops_dir,
        milestone_batch_size=4,
    )
    assert append_res["coalesced"] is True
    flushed = flush_digest(ops_dir=ops_dir, reason="manual_test")
    assert flushed is not None
    assert flushed.kind == EnvelopeKind.DIGEST
    assert coalescer.pending() == []


# ---------------------------------------------------------------------------
# 4. Deterministic Auto-Push Hook Backstop & Stop Hook Subprocess
# ---------------------------------------------------------------------------


def test_auto_push_done_json_gh_pr_create_dedup_and_silence(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    l0_cid = str(uuid.uuid4())
    cos_cid = str(uuid.uuid4())
    parent_cid = str(uuid.uuid4())
    worker_cid = str(uuid.uuid4())

    register_entry("@l0", l0_cid, role="l0", level="L0", ops_dir=ops_dir)
    register_entry("@cos", cos_cid, role="chief_of_staff", level="L1", topics=["#pr-ready"], ops_dir=ops_dir)
    register_entry("@lane:l2-lead", parent_cid, role="lead", level="L2", ops_dir=ops_dir)
    register_entry("@lane:worker-1", worker_cid, role="builder", level="L3", parent_cid=parent_cid, ops_dir=ops_dir)

    delivered, transport = _make_recording_transport()

    # 1. DONE.json write triggers DONE -> @parent AND PR_READY -> #pr-ready/@cos (no @l0 wake)
    done_path = tmp_path / "DONE.json"
    pr_url = "https://github.com/josh-p-dev/Fractalpus/pull/2260"
    done_path.write_text(
        json.dumps({"status": "done", "pr_url": pr_url, "summary": "E7 tests complete"}),
        encoding="utf-8",
    )
    done_event = {
        "hook_event_name": "PostToolUse",
        "tool_name": "write_file",
        "tool_input": {"path": str(done_path)},
        "conversation_id": worker_cid,
        "cwd": str(tmp_path),
    }
    res1 = handle_auto_push_event(done_event, ops_dir=ops_dir, transport=transport)
    assert res1["triggered"] is True
    assert res1["duplicate_suppressed"] is False
    assert {d["cid"] for d in delivered} == {parent_cid, cos_cid}
    assert l0_cid not in {d["cid"] for d in delivered}
    assert {d["kind"] for d in delivered} == {EnvelopeKind.DONE.value, EnvelopeKind.PR_READY.value}

    # 2. Re-firing the exact same DONE.json event is suppressed via receipt
    delivered.clear()
    res1_dup = handle_auto_push_event(done_event, ops_dir=ops_dir, transport=transport)
    assert res1_dup["duplicate_suppressed"] is True
    assert delivered == []

    # 3. gh pr create shell output triggers PR_READY to @cos without waking @l0, then deduplicates
    pr_url_2 = "https://github.com/josh-p-dev/Fractalpus/pull/2261"
    assert PR_URL_RE.search(pr_url_2) is not None
    gh_event = {
        "hook_event_name": "PostToolUse",
        "tool_name": "run_command",
        "tool_input": {"CommandLine": "gh pr create --title 'E7' --body 'body'"},
        "tool_output": f"Creating pull request...\n{pr_url_2}\n",
        "conversation_id": worker_cid,
        "cwd": str(tmp_path),
    }
    res_gh = handle_auto_push_event(gh_event, ops_dir=ops_dir, transport=transport)
    assert res_gh["triggered"] is True
    assert [d["cid"] for d in delivered] == [cos_cid]
    assert delivered[0]["kind"] == EnvelopeKind.PR_READY.value

    delivered.clear()
    res_gh_dup = handle_auto_push_event(gh_event, ops_dir=ops_dir, transport=transport)
    assert res_gh_dup["duplicate_suppressed"] is True
    assert delivered == []

    # 4. Unexpected Stop without DONE.json or push receipt writes silence marker
    silent_ws = tmp_path / "silent_worker_ws"
    silent_ws.mkdir()
    silent_cid = str(uuid.uuid4())
    stop_event = {
        "hook_event_name": "Stop",
        "conversation_id": silent_cid,
        "cwd": str(silent_ws),
    }
    res_stop = handle_auto_push_event(stop_event, ops_dir=ops_dir, transport=transport)
    assert res_stop["triggered"] is True
    assert res_stop["silence_marker"] is not None
    marker_path = Path(res_stop["silence_marker"])
    assert marker_path.is_file()
    marker_data = json.loads(marker_path.read_text(encoding="utf-8"))
    assert marker_data["status"] == "silent_without_done"
    assert marker_data["nudge_after_s"] == 120
    assert marker_data["parent_alert_after_s"] == 240
    assert marker_data["stop_count"] == 1


    # 5. Public aliases handle_event and handle_post_tool_or_stop work end-to-end
    pr_url_3 = "https://github.com/josh-p-dev/Fractalpus/pull/2262"
    pr_url_4 = "https://github.com/josh-p-dev/Fractalpus/pull/2263"
    delivered.clear()
    res_alias_1 = handle_event(
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "run_command",
            "tool_input": {"CommandLine": "gh pr create --title 'Alias1'"},
            "tool_output": f"{pr_url_3}\n",
            "conversation_id": worker_cid,
            "cwd": str(tmp_path),
        },
        ops_dir=ops_dir,
        transport=transport,
    )
    res_alias_2 = handle_post_tool_or_stop(
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "run_command",
            "tool_input": {"CommandLine": "gh pr create --title 'Alias2'"},
            "tool_output": f"{pr_url_4}\n",
            "conversation_id": worker_cid,
            "cwd": str(tmp_path),
        },
        ops_dir=ops_dir,
        transport=transport,
    )
    assert res_alias_1["triggered"] is True
    assert res_alias_2["triggered"] is True
    assert {d["payload"]["pr_url"] for d in delivered} == {pr_url_3, pr_url_4}


def test_stop_push_hook_subprocess_e2e(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    silent_ws = tmp_path / "hook_ws"
    silent_ws.mkdir()
    cid = str(uuid.uuid4())

    hook_input = {
        "hook_event_name": "Stop",
        "conversation_id": cid,
        "cwd": str(silent_ws),
    }
    env = dict(os.environ)
    env["FRACTALPUS_OPS_DIR"] = str(ops_dir)
    env["PYTHONPATH"] = str(REPO_ROOT)

    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "hooks" / "_stop_push_hook.py")],
        input=json.dumps(hook_input),
        text=True,
        capture_output=True,
        cwd=str(REPO_ROOT),
        env=env,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    stdout_json = json.loads(proc.stdout.strip())
    assert isinstance(stdout_json, dict)
    silence_files = list((ops_dir / "comms_silence").glob("*.json"))
    assert len(silence_files) == 1


# ---------------------------------------------------------------------------
# 5. Drop-In Bus CLI Cell & MCP Comms Tools
# ---------------------------------------------------------------------------


def test_bus_discovery_parser_collision_guard_and_cli_subprocess(tmp_path: Path) -> None:
    discovered = discover_bus_commands()
    discovered_names: set[str] = set()
    for spec in discovered:
        for name in getattr(spec, "names", ()):
            discovered_names.add(str(name))
    assert {"send", "directory", "inbox"}.issubset(discovered_names)

    # Parser setup with BOTH register_all_bus_commands and register_all_bus_cell_commands
    # must succeed on Python 3.11+ with ZERO argparse.ArgumentError collision!
    parser = argparse.ArgumentParser(prog="org_bus", allow_abbrev=False)
    subparsers = parser.add_subparsers(dest="cmd")
    register_all_bus_commands(subparsers)
    register_all_bus_cell_commands(subparsers)
    assert {"send", "directory", "inbox"}.issubset(set(subparsers.choices.keys()))

    ops_dir = tmp_path / ".ops"
    cid_1 = str(uuid.uuid4())
    cid_2 = str(uuid.uuid4())
    env = dict(os.environ)
    env["FRACTALPUS_OPS_DIR"] = str(ops_dir)
    env["PYTHONPATH"] = str(REPO_ROOT)

    def _run_bus(*cli_args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "org_bus.py"), *cli_args],
            text=True,
            capture_output=True,
            cwd=str(REPO_ROOT),
            env=env,
            timeout=20,
            check=False,
        )

    # directory register
    p_reg = _run_bus(
        "directory",
        "register",
        "--role-key",
        "@cos",
        "--cid",
        cid_1,
        "--role",
        "chief_of_staff",
        "--ops-dir",
        str(ops_dir),
        "--json",
    )
    assert p_reg.returncode == 0, p_reg.stderr
    assert json.loads(p_reg.stdout)["entry"]["conversation_id"] == cid_1

    # directory resolve
    p_res = _run_bus("directory", "resolve", "--address", "@cos", "--ops-dir", str(ops_dir), "--json")
    assert p_res.returncode == 0, p_res.stderr
    assert json.loads(p_res.stdout)["resolved"][0]["conversation_id"] == cid_1

    # directory rebind
    p_reb = _run_bus(
        "directory",
        "rebind",
        "--role-key",
        "@cos",
        "--new-cid",
        cid_2,
        "--old-cid",
        cid_1,
        "--ops-dir",
        str(ops_dir),
        "--json",
    )
    assert p_reb.returncode == 0, p_reb.stderr
    assert json.loads(p_reb.stdout)["result"]["conversation_id"] == cid_2

    # send --to @cos --kind PR_READY (spools to durable inbox since live transport unavailable)
    p_send = _run_bus(
        "send",
        "--to",
        "@cos",
        "--kind",
        "PR_READY",
        "--message",
        "CLI PR ready test",
        "--ops-dir",
        str(ops_dir),
        "--json",
    )
    assert p_send.returncode == 0, p_send.stderr
    send_out = json.loads(p_send.stdout)
    assert send_out["ok"] is True
    assert send_out["delivery_state"] in ("pushed_live", "spooled_inbox")

    # inbox list & drain
    p_list = _run_bus("inbox", "list", "--recipient", cid_2, "--ops-dir", str(ops_dir), "--json")
    assert p_list.returncode == 0, p_list.stderr
    assert json.loads(p_list.stdout)["count"] == 1

    p_drain = _run_bus("inbox", "drain", "--recipient", cid_2, "--ops-dir", str(ops_dir), "--json")
    assert p_drain.returncode == 0, p_drain.stderr
    assert json.loads(p_drain.stdout)["count"] == 1

    p_after = _run_bus("inbox", "list", "--recipient", cid_2, "--ops-dir", str(ops_dir), "--json")
    assert p_after.returncode == 0, p_after.stderr
    assert json.loads(p_after.stdout)["count"] == 0

    # Legacy send <cid> --msg "hi" --dry-run backward compatibility
    p_legacy = _run_bus("send", cid_2, "--msg", "hi", "--dry-run")
    assert p_legacy.returncode == 0, p_legacy.stderr


def test_mcp_comms_tools_and_fail_closed_security(tmp_path: Path) -> None:
    tool_names = {spec.name for spec in COMMS_TOOL_SPECS}
    assert tool_names == {"bus_send", "bus_directory", "bus_inbox"}
    listed = list_comms_tools()
    assert {item["name"] for item in listed} == tool_names

    ops_rel = ".ops"
    cos_cid = str(uuid.uuid4())
    delivered, transport = _make_recording_transport()

    reg = call_comms_tool(
        "bus_directory",
        {
            "action": "register",
            "role_key": "@cos",
            "conversation_id": cos_cid,
            "role": "chief_of_staff",
            "ops_dir": ops_rel,
        },
        repo_root=tmp_path,
    )
    assert reg["entry"]["conversation_id"] == cos_cid

    res_send = call_comms_tool(
        "bus_send",
        {
            "to": "@cos",
            "kind": "PR_READY",
            "message": "MCP PR ready",
            "ops_dir": ops_rel,
        },
        repo_root=tmp_path,
        transport=transport,
    )
    assert res_send["ok"] is True
    assert [d["cid"] for d in delivered] == [cos_cid]

    # Spool one message and drain via bus_inbox
    spool_to_inbox(
        cos_cid,
        make_envelope("@cos", EnvelopeKind.HANDOFF, message="MCP inbox item"),
        ops_dir=tmp_path / ops_rel,
    )
    inbox_res = call_comms_tool(
        "bus_inbox",
        {"action": "drain", "recipient": cos_cid, "ops_dir": ops_rel},
        repo_root=tmp_path,
    )
    assert len(inbox_res["messages"]) == 1
    assert inbox_res["messages"][0]["envelope"]["message"] == "MCP inbox item"

    # Fail-closed path traversal rejection
    with pytest.raises(MCPToolError):
        call_comms_tool(
            "bus_directory",
            {"action": "list", "ops_dir": "../outside"},
            repo_root=tmp_path,
        )

    # Fail-closed forbidden secret path rejection (.env)
    with pytest.raises(MCPToolError):
        call_comms_tool(
            "bus_directory",
            {"action": "list", "ops_dir": ".env"},
            repo_root=tmp_path,
        )
