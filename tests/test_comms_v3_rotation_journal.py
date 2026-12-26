"""Real-behavior tests for Comms v3 zero-drop logical role rotation journal,
active shift-card filtering, cursor persistence, urgent-only drain, and secret redaction.
"""
from __future__ import annotations

import json
from pathlib import Path
import uuid

from fractalpus.comms.directory import (
    discover_shift_cards,
    drain_inbox_for_session_start,
    drain_urgent_inbox,
    get_inbox_cursor,
    get_rotation_journal,
    list_inbox,
    rebind_logical_role,
    register_entry,
    resolve_address,
    spool_to_inbox,
)
from fractalpus.comms.envelope import (
    CommsEnvelopeV1,
    EnvelopeKind,
    make_envelope,
)
from fractalpus.comms.router import send_comms_message


def _make_rotation_transport(
    live_cids: set[str],
) -> tuple[list[dict[str, object]], object]:
    """Return (delivered_records, transport_callable).

    Succeeds for CIDs currently in `live_cids` and simulates an HTTP 404
    transport failure for stale/mid-rotation CIDs.
    """
    delivered: list[dict[str, object]] = []

    def _transport(cid: str, text: str, envelope: CommsEnvelopeV1) -> dict[str, object]:
        if cid not in live_cids:
            return {
                "ok": False,
                "transport": "http_404",
                "error": f"HTTP 404 Not Found: stale cid {cid}",
            }
        delivered.append(
            {
                "cid": cid,
                "text": text,
                "kind": envelope.kind.value,
                "priority": envelope.priority.value,
                "to": envelope.to,
                "envelope_id": envelope.envelope_id,
                "idempotency_key": envelope.idempotency_key,
                "message": envelope.message,
            }
        )
        return {"ok": True, "transport": "http_live", "cid": cid}

    return delivered, _transport


# ---------------------------------------------------------------------------
# 1. 20-Rotation Stress Suite (@l0, @cos, @parent)
# ---------------------------------------------------------------------------


def test_twenty_rotation_stress_l0_cos_parent_zero_drop_zero_dup(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"

    l0_cid = str(uuid.uuid4())
    cos_cid = str(uuid.uuid4())
    parent_cid = str(uuid.uuid4())
    child_cid = str(uuid.uuid4())

    live_cids: set[str] = {l0_cid, cos_cid, parent_cid, child_cid}
    delivered_live, transport = _make_rotation_transport(live_cids)

    register_entry("@l0", l0_cid, role="l0", level="L0", slot="l0-main", ops_dir=ops_dir)
    register_entry(
        "@cos",
        cos_cid,
        role="chief_of_staff",
        level="L1",
        slot="cos-main",
        topics=["#pr-ready"],
        ops_dir=ops_dir,
    )
    register_entry(
        "@lane:parent-lead",
        parent_cid,
        role="domain_lead",
        level="L2",
        slot="parent-lead",
        parent_cid=l0_cid,
        ops_dir=ops_dir,
    )
    register_entry(
        "@lane:child-worker",
        child_cid,
        role="builder",
        level="L3",
        slot="child-worker",
        parent_cid=parent_cid,
        ops_dir=ops_dir,
    )

    expected_keys: set[str] = set()
    received_keys: list[str] = []

    l0_history: list[str] = [l0_cid]
    cos_history: list[str] = [cos_cid]
    parent_history: list[str] = [parent_cid]

    for rot in range(1, 21):
        # 1) Live delivery to @l0, @cos, and @parent before rotation
        live_l0_res = send_comms_message(
            "@l0",
            EnvelopeKind.BLOCKED,
            message=f"rot-{rot}-l0-live",
            idempotency_key=f"idem-l0-live-{rot}",
            ops_dir=ops_dir,
            transport=transport,
        )
        assert live_l0_res["delivery_state"] == "pushed_live"
        expected_keys.add(f"idem-l0-live-{rot}")

        live_cos_res = send_comms_message(
            "@cos",
            EnvelopeKind.PR_READY,
            message=f"rot-{rot}-cos-live",
            idempotency_key=f"idem-cos-live-{rot}",
            ops_dir=ops_dir,
            transport=transport,
        )
        assert live_cos_res["delivery_state"] == "pushed_live"
        expected_keys.add(f"idem-cos-live-{rot}")

        # Verify @parent resolves to current parent_cid even though child still references initial parent_cid
        resolved_parent = resolve_address("@parent", sender_cid=child_cid, ops_dir=ops_dir)
        assert [r["conversation_id"] for r in resolved_parent] == [parent_cid]

        live_parent_res = send_comms_message(
            "@parent",
            EnvelopeKind.DONE,
            message=f"rot-{rot}-parent-live",
            sender_cid=child_cid,
            idempotency_key=f"idem-parent-live-{rot}",
            ops_dir=ops_dir,
            transport=transport,
        )
        assert live_parent_res["delivery_state"] == "pushed_live"
        expected_keys.add(f"idem-parent-live-{rot}")

        # 2) Duplicate retry BEFORE rotation must be suppressed with zero double-delivery
        dup_before = send_comms_message(
            "@l0",
            EnvelopeKind.BLOCKED,
            message=f"rot-{rot}-l0-live",
            idempotency_key=f"idem-l0-live-{rot}",
            ops_dir=ops_dir,
            transport=transport,
        )
        assert dup_before["delivery_state"] == "duplicate_suppressed"
        assert dup_before["pushed_count"] == 0

        # 3) Mid-rotation HTTP 404 failure: mark old CIDs stale so messages spool into inbox
        live_cids.discard(l0_cid)
        live_cids.discard(cos_cid)
        live_cids.discard(parent_cid)

        spool_l0_res = send_comms_message(
            "@l0",
            EnvelopeKind.HANDOFF,
            message=f"rot-{rot}-l0-mid404",
            idempotency_key=f"idem-l0-mid404-{rot}",
            ops_dir=ops_dir,
            transport=transport,
        )
        assert spool_l0_res["delivery_state"] == "spooled_inbox"
        expected_keys.add(f"idem-l0-mid404-{rot}")

        spool_cos_res = send_comms_message(
            "@cos",
            EnvelopeKind.PR_READY,
            message=f"rot-{rot}-cos-mid404",
            idempotency_key=f"idem-cos-mid404-{rot}",
            ops_dir=ops_dir,
            transport=transport,
        )
        assert spool_cos_res["delivery_state"] == "spooled_inbox"
        expected_keys.add(f"idem-cos-mid404-{rot}")

        spool_parent_res = send_comms_message(
            "@parent",
            EnvelopeKind.BLOCKED,
            message=f"rot-{rot}-parent-mid404",
            sender_cid=child_cid,
            idempotency_key=f"idem-parent-mid404-{rot}",
            ops_dir=ops_dir,
            transport=transport,
        )
        assert spool_parent_res["delivery_state"] == "spooled_inbox"
        expected_keys.add(f"idem-parent-mid404-{rot}")

        # 4) Rotate @l0, @cos, and @lane:parent-lead via rebind_logical_role
        next_l0 = str(uuid.uuid4())
        next_cos = str(uuid.uuid4())
        next_parent = str(uuid.uuid4())

        reb_l0 = rebind_logical_role("@l0", next_l0, old_cid=l0_cid, ops_dir=ops_dir)
        reb_cos = rebind_logical_role("@cos", next_cos, old_cid=cos_cid, ops_dir=ops_dir)
        reb_parent = rebind_logical_role(
            "@lane:parent-lead", next_parent, old_cid=parent_cid, ops_dir=ops_dir
        )

        assert reb_l0["migrated_count"] >= 1
        assert reb_cos["migrated_count"] >= 1
        assert reb_parent["migrated_count"] >= 1

        l0_cid, cos_cid, parent_cid = next_l0, next_cos, next_parent
        l0_history.append(l0_cid)
        cos_history.append(cos_cid)
        parent_history.append(parent_cid)
        live_cids.update({l0_cid, cos_cid, parent_cid})

        # Verify strictly monotonic seq on migrated spooled records
        for active_cid in (l0_cid, cos_cid, parent_cid):
            spooled_records = list_inbox(active_cid, ops_dir=ops_dir)
            seqs = [rec["seq"] for rec in spooled_records]
            assert seqs == sorted(seqs) and len(seqs) == len(set(seqs))
            assert all(isinstance(s, int) and s >= 1 for s in seqs)

        # 5) Duplicate retry AFTER rotation must STILL be suppressed (cursor lineage migrated)
        dup_after = send_comms_message(
            "@l0",
            EnvelopeKind.BLOCKED,
            message=f"rot-{rot}-l0-live",
            idempotency_key=f"idem-l0-live-{rot}",
            ops_dir=ops_dir,
            transport=transport,
        )
        assert dup_after["delivery_state"] == "duplicate_suppressed"
        assert dup_after["pushed_count"] == 0

        # 6) Interleave urgent-only drains and session-start drains across rotations
        if rot % 3 == 0:
            urgent_l0 = drain_urgent_inbox(l0_cid, ops_dir=ops_dir, ack=True)
            for rec in urgent_l0:
                received_keys.append(str(rec["idempotency_key"]))

            urgent_parent = drain_urgent_inbox(parent_cid, ops_dir=ops_dir, ack=True)
            for rec in urgent_parent:
                received_keys.append(str(rec["idempotency_key"]))

        if rot % 5 == 0:
            ss_l0 = drain_inbox_for_session_start(l0_cid, role="l0", level="L0", ops_dir=ops_dir)
            for env in ss_l0["envelopes"]:
                received_keys.append(str(env["idempotency_key"]))

            ss_cos = drain_inbox_for_session_start(
                cos_cid, role="chief_of_staff", level="L1", ops_dir=ops_dir
            )
            for env in ss_cos["envelopes"]:
                received_keys.append(str(env["idempotency_key"]))

            ss_parent = drain_inbox_for_session_start(
                parent_cid, role="domain_lead", slot="parent-lead", level="L2", ops_dir=ops_dir
            )
            for env in ss_parent["envelopes"]:
                received_keys.append(str(env["idempotency_key"]))

    # Final drain on the 20th-rotation CIDs to collect any remaining migrated messages
    for cid, role, slot, level in (
        (l0_cid, "l0", "l0-main", "L0"),
        (cos_cid, "chief_of_staff", "cos-main", "L1"),
        (parent_cid, "domain_lead", "parent-lead", "L2"),
    ):
        final_drain = drain_inbox_for_session_start(
            cid, role=role, slot=slot, level=level, ops_dir=ops_dir
        )
        for env in final_drain["envelopes"]:
            received_keys.append(str(env["idempotency_key"]))

    # Combine live deliveries and drained deliveries
    for rec in delivered_live:
        received_keys.append(str(rec["idempotency_key"]))

    # 100% delivery (0 drops) and 0 duplicates
    assert len(received_keys) == len(set(received_keys)), "Duplicate delivery detected"
    assert set(received_keys) == expected_keys, (
        f"Dropped messages: {expected_keys - set(received_keys)}"
    )

    # Verify @parent still resolves to the 20th rotated parent_cid
    final_parent_resolved = resolve_address("@parent", sender_cid=child_cid, ops_dir=ops_dir)
    assert [r["conversation_id"] for r in final_parent_resolved] == [parent_cid]

    # Verify _rotation_journal.jsonl via get_rotation_journal
    expected_rotations = len(l0_history) - 1
    expected_total_entries = expected_rotations * 3
    journal = get_rotation_journal(ops_dir=ops_dir)
    assert len(journal) == expected_total_entries
    assert [entry["rotation_seq"] for entry in journal] == list(range(1, expected_total_entries + 1))

    l0_journal = [e for e in journal if e["role_key"] == "@l0"]
    cos_journal = [e for e in journal if e["role_key"] == "@cos"]
    parent_journal = [e for e in journal if e["role_key"] == "@lane:parent-lead"]
    assert len(l0_journal) == expected_rotations
    assert len(cos_journal) == expected_rotations
    assert len(parent_journal) == expected_rotations
    assert l0_journal[-1]["new_cid"] == l0_cid
    assert l0_journal[-1]["previous_cids"] == l0_history[:-1]
    assert all(e["migrated_count"] >= 1 for e in l0_journal)


# ---------------------------------------------------------------------------
# 2. RSI Live Dogfood Regression Test (120 Retired Shift Cards)
# ---------------------------------------------------------------------------


def test_rsi_live_dogfood_120_retired_shift_cards_and_fallback(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    # Create 120 retired/archived/completed/superseded shift cards covering ALL inactive signals
    inactive_variants: list[dict[str, object]] = [
        {"archived": True},
        {"retired_utc": "2026-01-01T00:00:00Z"},
        {"archived_utc": "2026-01-02T00:00:00Z"},
        {"status": "retired"},
        {"status": "done"},
        {"status": "closed"},
        {"status": "completed"},
        {"state": "superseded"},
        {"successor_cid": str(uuid.uuid4())},
        {"status": "terminated"},
    ]

    retired_count = 120
    for idx in range(retired_count):
        variant = inactive_variants[idx % len(inactive_variants)]
        is_cos = idx % 2 == 0
        card: dict[str, object] = {
            "conversation_id": str(uuid.uuid4()),
            "role": "chief_of_staff" if is_cos else "l0",
            "level": "L1" if is_cos else "L0",
            "slot": f"retired-slot-{idx}",
            **variant,
        }
        (shifts_dir / f"retired-{idx:03d}.json").write_text(
            json.dumps(card), encoding="utf-8"
        )

    live_cos_cid = str(uuid.uuid4())
    live_l0_cid = str(uuid.uuid4())
    register_entry("@cos", live_cos_cid, role="chief_of_staff", level="L1", slot="cos-live", ops_dir=ops_dir)
    register_entry("@l0", live_l0_cid, role="l0", level="L0", slot="l0-live", ops_dir=ops_dir)

    # resolve_address returns ONLY the 1 live directory entry (zero retired bloat)
    cos_resolved = resolve_address("@cos", ops_dir=ops_dir)
    assert len(cos_resolved) == 1
    assert cos_resolved[0]["conversation_id"] == live_cos_cid
    assert cos_resolved[0]["source"] == "directory"

    l0_resolved = resolve_address("@l0", ops_dir=ops_dir)
    assert len(l0_resolved) == 1
    assert l0_resolved[0]["conversation_id"] == live_l0_cid
    assert l0_resolved[0]["source"] == "directory"

    # discover_shift_cards(include_inactive=False) excludes all 120; include_inactive=True includes all 120
    assert discover_shift_cards(ops_dir=ops_dir, include_inactive=False) == []
    all_cards = discover_shift_cards(ops_dir=ops_dir, include_inactive=True)
    assert len(all_cards) == retired_count

    # Superseded previous_cids must NEVER leak back even if an active shift card has that old CID
    next_cos_cid = str(uuid.uuid4())
    rebind_logical_role("@cos", next_cos_cid, old_cid=live_cos_cid, ops_dir=ops_dir)
    (shifts_dir / "stale-active-cos.json").write_text(
        json.dumps(
            {
                "conversation_id": live_cos_cid,
                "role": "chief_of_staff",
                "level": "L1",
                "slot": "cos-live",
                "status": "active",
            }
        ),
        encoding="utf-8",
    )
    cos_after_rebind = resolve_address("@cos", ops_dir=ops_dir)
    assert [r["conversation_id"] for r in cos_after_rebind] == [next_cos_cid]
    assert cos_after_rebind[0]["source"] == "directory"

    # Fallback to active shift cards ONLY when directory has no live entry for that address
    fallback_cid = str(uuid.uuid4())
    (shifts_dir / "active-fallback-worker.json").write_text(
        json.dumps(
            {
                "conversation_id": fallback_cid,
                "role": "verifier",
                "level": "L3",
                "slot": "fallback-worker",
                "status": "active",
            }
        ),
        encoding="utf-8",
    )
    fb_resolved = resolve_address("@lane:fallback-worker", ops_dir=ops_dir)
    assert len(fb_resolved) == 1
    assert fb_resolved[0]["conversation_id"] == fallback_cid
    assert fb_resolved[0]["source"] == "shift_card"

    # Once a live directory entry is registered for that lane, directory wins exclusively
    live_lane_cid = str(uuid.uuid4())
    register_entry(
        "@lane:fallback-worker",
        live_lane_cid,
        role="verifier",
        level="L3",
        slot="fallback-worker",
        ops_dir=ops_dir,
    )
    dir_resolved = resolve_address("@lane:fallback-worker", ops_dir=ops_dir)
    assert len(dir_resolved) == 1
    assert dir_resolved[0]["conversation_id"] == live_lane_cid
    assert dir_resolved[0]["source"] == "directory"


# ---------------------------------------------------------------------------
# 3. Cursor Persistence, Urgent-Only Drain & Secret Redaction Test
# ---------------------------------------------------------------------------


def test_cursor_persistence_urgent_only_drain_and_secret_redaction(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    cos_cid = str(uuid.uuid4())
    register_entry("@cos", cos_cid, role="chief_of_staff", level="L1", slot="cos-main", ops_dir=ops_dir)

    gh_secret = "ghp_" + "AbCdEf0123456789AbCdEf0123456789AbCd"
    sk_secret = "sk-proj-" + "SuperSecretKeyValue1234567890abcd"
    bearer_secret = "Bearer " + "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.topsecretpayload"
    raw_secrets = [
        gh_secret,
        sk_secret,
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.topsecretpayload",
    ]

    env_urgent = make_envelope(
        "@cos",
        EnvelopeKind.BLOCKED,
        message=f"Urgent blocker with {gh_secret}",
        payload={"auth_header": bearer_secret},
        idempotency_key="idem-urgent-1",
    )
    env_normal = make_envelope(
        "@cos",
        EnvelopeKind.PR_READY,
        message=f"Normal PR ready with {sk_secret}",
        payload={"token": sk_secret},
        idempotency_key="idem-normal-1",
    )
    env_digest = make_envelope(
        "@cos",
        EnvelopeKind.PROGRESS,
        message=f"Digest tick with {bearer_secret}",
        payload={"notes": f"key={gh_secret}"},
        idempotency_key="idem-digest-1",
    )

    r_u = spool_to_inbox(cos_cid, env_urgent, ops_dir=ops_dir)
    r_n = spool_to_inbox(cos_cid, env_normal, ops_dir=ops_dir)
    r_d = spool_to_inbox(cos_cid, env_digest, ops_dir=ops_dir)
    assert r_u["spooled"] is True
    assert r_n["spooled"] is True
    assert r_d["spooled"] is True

    # Also append a HIGH-priority record on disk to verify HIGH is drained alongside URGENT
    inbox_path = Path(r_u["inbox_path"])
    high_record = {
        "seq": 99,
        "recipient_key": cos_cid,
        "logical_key": "@cos",
        "idempotency_key": "idem-high-1",
        "reason": "manual_high_priority",
        "spooled_at_utc": "2026-01-01T00:00:00Z",
        "envelope": {
            "schema_version": "1.0",
            "envelope_id": uuid.uuid4().hex,
            "timestamp_utc": "2026-01-01T00:00:00Z",
            "idempotency_key": "idem-high-1",
            "to": "@cos",
            "kind": "HEARTBEAT_ALERT",
            "priority": "HIGH",
            "message": "High priority alert",
            "payload": {},
        },
    }
    with open(inbox_path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(high_record) + "\n")

    # drain_urgent_inbox drains ONLY URGENT/HIGH and leaves NORMAL/DIGEST intact on disk
    drained_urgent = drain_urgent_inbox(cos_cid, ops_dir=ops_dir, ack=True)
    assert {rec["idempotency_key"] for rec in drained_urgent} == {
        "idem-urgent-1",
        "idem-high-1",
    }

    remaining = list_inbox(cos_cid, ops_dir=ops_dir)
    assert {rec["idempotency_key"] for rec in remaining} == {
        "idem-normal-1",
        "idem-digest-1",
    }

    # Verify <safe_recipient>.cursor.json exists with exact frozen schema fields
    cursor_via_api = get_inbox_cursor(cos_cid, ops_dir=ops_dir)
    cursor_path = ops_dir / "bus_inbox" / f"{cos_cid}.cursor.json"
    assert cursor_path.is_file()
    cursor_raw = json.loads(cursor_path.read_text(encoding="utf-8"))

    expected_cursor_keys = {
        "schema_version",
        "recipient_key",
        "last_seq",
        "last_acked_seq",
        "acked_idempotency_keys",
        "updated_at_utc",
    }
    assert expected_cursor_keys.issubset(set(cursor_raw.keys()))
    assert cursor_raw["schema_version"] == "1.0"
    assert cursor_raw["recipient_key"] == cos_cid
    assert isinstance(cursor_raw["last_seq"], int) and cursor_raw["last_seq"] >= 1
    assert isinstance(cursor_raw["last_acked_seq"], int) and cursor_raw["last_acked_seq"] >= 1
    assert "idem-urgent-1" in cursor_raw["acked_idempotency_keys"]
    assert "idem-high-1" in cursor_raw["acked_idempotency_keys"]
    assert isinstance(cursor_raw["updated_at_utc"], str) and cursor_raw["updated_at_utc"]
    assert cursor_via_api == cursor_raw

    # Subsequent duplicate re-spooling of already-acked idempotency_key is blocked
    respool_dup = spool_to_inbox(cos_cid, env_urgent, ops_dir=ops_dir)
    assert respool_dup["spooled"] is False
    assert respool_dup["duplicate"] is True

    # Subsequent re-routing of already-acked idempotency_key is blocked
    delivered, transport = _make_rotation_transport({cos_cid})
    reroute_dup = send_comms_message(
        "@cos",
        EnvelopeKind.BLOCKED,
        message="Retry urgent blocker",
        idempotency_key="idem-urgent-1",
        ops_dir=ops_dir,
        transport=transport,
    )
    assert reroute_dup["delivery_state"] == "duplicate_suppressed"
    assert delivered == []

    # Trigger a rotation so _rotation_journal.jsonl is also written on disk
    next_cos_cid = str(uuid.uuid4())
    rebind_logical_role("@cos", next_cos_cid, old_cid=cos_cid, ops_dir=ops_dir)
    assert len(get_rotation_journal(ops_dir=ops_dir)) == 1

    # Verify zero raw secrets exist anywhere on disk (cursor JSON, rotation journal, inbox JSONL)
    persisted_files = [p for p in ops_dir.rglob("*") if p.is_file()]
    assert persisted_files
    for file_path in persisted_files:
        content = file_path.read_text(encoding="utf-8", errors="ignore")
        for secret in raw_secrets:
            assert secret not in content, f"Raw secret leaked in {file_path}"
