"""Regression tests for BB-5B cross-runtime comms compatibility (P1 #7, P1 #8, P1 #17)."""
from __future__ import annotations

import json
import pathlib
import threading

from fractalpus.comms import directory as comms_dir
from fractalpus.comms.envelope import CommsEnvelopeV1, EnvelopeKind


def test_p1_7_envelope_from_dict_falls_back_to_body_when_message_empty() -> None:
    env = CommsEnvelopeV1.from_dict(
        {
            "schema_version": "1.0",
            "to": "cid-l0",
            "kind": "HEARTBEAT_ALERT",
            "priority": "URGENT",
            "message": "",
            "body": "Child cid-123 silent for 300s",
        }
    )
    assert env.kind == EnvelopeKind.HEARTBEAT_ALERT
    assert env.message == "Child cid-123 silent for 300s"
    assert "Child cid-123 silent for 300s" in env.render_push_text()

    # Non-empty message still takes precedence over body.
    env_msg = CommsEnvelopeV1.from_dict(
        {
            "to": "cid-l0",
            "kind": "PROGRESS",
            "message": "explicit message",
            "body": "fallback body",
        }
    )
    assert env_msg.message == "explicit message"

    # Whitespace-only or None message falls back to body (with secret redaction).
    env_none = CommsEnvelopeV1.from_dict(
        {
            "to": "cid-l0",
            "kind": "BLOCKED",
            "message": None,
            "body": "token=" + "ghp_" + "1234567890abcdef1234567890",
        }
    )
    assert ("ghp" + "_") not in env_none.message
    assert "REDACTED" in env_none.message


def test_p1_7_drain_inbox_renders_unknown_kind_blood_envelope_without_dropping(
    tmp_path: pathlib.Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    inbox_dir = ops_dir / "bus_inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    cid = "cid-session-1"
    inbox_file = inbox_dir / f"{cid}.jsonl"

    blood_records = [
        {
            "recipient_key": cid,
            "idempotency_key": "watchdog-rb-1",
            "reason": "canary failed",
            "spooled_at_utc": "2026-12-26T00:00:00Z",
            "envelope": {
                "schema_version": "1.0",
                "id": "watchdog-rb-1",
                "idempotency_key": "watchdog-rb-1",
                "kind": "HOOK_WATCHDOG_ROLLBACK",
                "priority": "URGENT",
                "from": "hook_watchdog",
                "to": "@l0",
                "subject": "Hook watchdog rollback",
                "body": "Rolled back broken hook binary with api_key=" + "sk-" + "proj-secret1234567890",
            },
        },
        {
            "recipient_key": cid,
            "idempotency_key": "ci-alert-1",
            "envelope": {
                "schema_version": "1.0",
                "idempotency_key": "ci-alert-1",
                "kind": "HEARTBEAT_ALERT",
                "priority": "URGENT",
                "to": cid,
                "body": "Stalled lane cid-worker-9",
            },
        },
    ]
    inbox_file.write_text(
        "\n".join(json.dumps(r) for r in blood_records) + "\n",
        encoding="utf-8",
    )

    res = comms_dir.drain_inbox_for_session_start(cid, ops_dir=ops_dir)
    assert res["drained_count"] == 2
    summary = res["rendered_summary"]
    assert "HOOK_WATCHDOG_ROLLBACK" in summary
    assert "Hook watchdog rollback" in summary
    assert "Rolled back broken hook binary" in summary
    assert ("sk-" + "proj-secret") not in summary
    assert "Stalled lane cid-worker-9" in summary
    assert "[COMMS:URGENT:HEARTBEAT_ALERT]" in summary


def test_p1_8_canonical_inbox_lock_sentinel_and_concurrent_spool_drain(
    tmp_path: pathlib.Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    cid = "cid-lock-parity"
    inbox_path = comms_dir._inbox_file(cid, ops_dir)
    lock_path = comms_dir._inbox_lock_file(cid, ops_dir)

    # Canonical sentinel shared with Blood std.sys.Fs.try_lock_path(jsonl_path):
    # <inbox_dir>/.<safe_cid>.jsonl.lock (never .jsonl.lock.lock).
    assert lock_path == inbox_path.parent / f".{inbox_path.name}.lock"
    assert not lock_path.name.endswith(".lock.lock")

    errors: list[Exception] = []
    drained_all: list[dict] = []

    def _producer(worker_id: int) -> None:
        try:
            for i in range(10):
                comms_dir.spool_to_inbox(
                    cid,
                    {
                        "to": cid,
                        "kind": "PROGRESS",
                        "message": f"w{worker_id}-m{i}",
                        "idempotency_key": f"w{worker_id}-m{i}",
                    },
                    ops_dir=ops_dir,
                )
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def _consumer() -> None:
        try:
            for _ in range(25):
                drained_all.extend(comms_dir.drain_inbox(cid, ops_dir=ops_dir, ack=True))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_producer, args=(w,)) for w in range(3)]
    threads.append(threading.Thread(target=_consumer))
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)

    drained_all.extend(comms_dir.drain_inbox(cid, ops_dir=ops_dir, ack=True))
    assert not errors
    seen_ids = {rec.get("idempotency_key") for rec in drained_all}
    expected_ids = {f"w{w}-m{i}" for w in range(3) for i in range(10)}
    assert seen_ids == expected_ids


def test_p1_17_register_entry_same_cid_preserves_rebound_at_utc_but_new_cid_does_not(
    tmp_path: pathlib.Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    comms_dir.rebind_logical_role("l1/main", "cid-new", old_cid="cid-old", ops_dir=ops_dir)
    dir_path = ops_dir / "bus_directory.json"
    dir_data = json.loads(dir_path.read_text(encoding="utf-8"))
    dir_data["entries"]["l1/main"]["rebound_at_utc"] = "2026-12-26T10:00:00Z"
    dir_data["entries"]["l1/main"]["updated_at_utc"] = "2026-12-26T10:00:00Z"
    dir_path.write_text(json.dumps(dir_data), encoding="utf-8")

    same_refresh = comms_dir.register_entry(
        "l1/main",
        "cid-new",
        slot="l1_main",
        role="domain_lead",
        level="L1",
        ops_dir=ops_dir,
    )
    assert same_refresh["rebound_at_utc"] == "2026-12-26T10:00:00Z"
    assert same_refresh["updated_at_utc"] != "2026-12-26T10:00:00Z"

    # Registering a brand-new CID does not carry forward the prior CID's rebound_at_utc.
    different_cid = comms_dir.register_entry(
        "l1/main",
        "cid-unrelated",
        slot="l1_main",
        role="domain_lead",
        level="L1",
        ops_dir=ops_dir,
    )
    assert "rebound_at_utc" not in different_cid
    assert "cid-new" in different_cid["previous_cids"]
