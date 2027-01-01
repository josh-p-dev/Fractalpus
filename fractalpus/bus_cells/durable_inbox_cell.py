"""Durable file-inbox cell extracted verbatim from scripts/org_bus.py."""
from __future__ import annotations

import json
import os
import pathlib
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any

from ._shared import get_org_bus

_HTTP_STATUS_RE = re.compile(r"\bHTTP(?:\s+Error)?\s+(\d{3})\b")
_MONOTONIC_TS_LOCK = threading.Lock()
_LAST_INBOX_TS_NS: dict[str, int] = {}


def _emit_cell_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.bus_cells.durable_inbox_cell"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"bus_cells:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _resolve_bus_inbox_dir(inbox_dir: pathlib.Path | str | None = None) -> pathlib.Path:
    if inbox_dir is not None and str(inbox_dir).strip():
        return pathlib.Path(inbox_dir)
    env_dir = os.environ.get("FRACTALPUS_BUS_INBOX_DIR", "").strip()
    if env_dir:
        return pathlib.Path(env_dir)
    return pathlib.Path(".ops") / "bus_inbox"


def _parse_http_status(error_text: str) -> int | None:
    m = _HTTP_STATUS_RE.search(str(error_text or ""))
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


DURABLE_MESSAGE_STATES = ("queued", "notified", "delivered", "acknowledged")
_DURABLE_PENDING_STATES = frozenset({"queued", "unread", "notified", "delivered"})
_DURABLE_SCAN_STATES = frozenset({"queued", "unread", "notified"})


def _durable_inbox_telemetry(target_dir: pathlib.Path, clean_cid: str) -> dict[str, int]:
    """Count durable inbox messages by lifecycle state for `clean_cid`."""
    counts = {
        "queued": 0,
        "notified": 0,
        "delivered": 0,
        "acknowledged": 0,
        "superseded": 0,
    }
    if not target_dir.is_dir():
        return counts
    for p in target_dir.glob("*.json"):
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        if str(data.get("conversation_id") or "").strip() != clean_cid:
            continue
        st = str(data.get("status") or "").strip().lower()
        if st == "unread":
            st = "queued"
        if st in counts:
            counts[st] += 1
    return counts


def write_durable_inbox_sentinel(
    cid: str,
    text: str,
    *,
    error: str,
    http_status: int | None = 404,
    inbox_dir: pathlib.Path | str | None = None,
    message_id: str | None = None,
    idempotency_key: str | None = None,
    supersedes_id: str | None = None,
) -> pathlib.Path:
    """Persist an undelivered bus message to the durable file inbox atomically."""
    ob = get_org_bus()
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        raise ValueError("conversation_id must be a non-empty string.")
    target_dir = ob._resolve_bus_inbox_dir(inbox_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_cid = re.sub(r"[^A-Za-z0-9._-]+", "_", clean_cid)[:64] or "default"
    ts_ns = time.time_ns()
    rand_hex = os.urandom(4).hex()
    msg_id = str(message_id or "").strip() or f"msg_{ts_ns}_{rand_hex}"
    idem_key = str(idempotency_key or "").strip()
    sup_id = str(supersedes_id or "").strip()

    existing_path: pathlib.Path | None = None
    existing_msg_id: str | None = None
    sentinel_path: pathlib.Path | None = None

    with ob._manifest_file_lock(target_dir / f".{safe_cid}.inbox.lock"):
        if idem_key or message_id:
            for existing in sorted(target_dir.glob("*.json")):
                if not existing.is_file():
                    continue
                try:
                    edata = json.loads(existing.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError, TypeError):
                    continue
                if not isinstance(edata, dict):
                    continue
                if str(edata.get("conversation_id") or "").strip() != clean_cid:
                    continue
                if (idem_key and str(edata.get("idempotency_key") or "").strip() == idem_key) or (
                    message_id and str(edata.get("message_id") or "").strip() == msg_id
                ):
                    existing_msg_id = str(edata.get("message_id") or "").strip() or msg_id
                    existing_path = existing
                    break

        if existing_path is None:
            if sup_id:
                sup_utc = ob._utc_now_iso()
                for existing in sorted(target_dir.glob("*.json")):
                    if not existing.is_file():
                        continue
                    try:
                        edata = json.loads(existing.read_text(encoding="utf-8-sig"))
                    except (OSError, ValueError, TypeError):
                        continue
                    if not isinstance(edata, dict):
                        continue
                    if str(edata.get("conversation_id") or "").strip() != clean_cid:
                        continue
                    if str(edata.get("message_id") or "").strip() == sup_id:
                        est = str(edata.get("status") or "").strip().lower()
                        if est not in {"acknowledged", "superseded"}:
                            updated = dict(edata)
                            updated["status"] = "superseded"
                            updated["superseded_by"] = msg_id
                            updated["superseded_utc"] = sup_utc
                            ob._atomic_write_json(existing, updated)

            with _MONOTONIC_TS_LOCK:
                now_ns = time.time_ns()
                prev_ns = _LAST_INBOX_TS_NS.get(clean_cid, 0)
                ts_ns = now_ns if now_ns > prev_ns else prev_ns + 1
                _LAST_INBOX_TS_NS[clean_cid] = ts_ns
            if not message_id:
                msg_id = f"msg_{ts_ns}_{rand_hex}"
            sentinel_path = target_dir / f"{safe_cid}_{ts_ns}_{rand_hex}.json"
            payload: dict[str, Any] = {
                "message_id": msg_id,
                "conversation_id": clean_cid,
                "message": str(text),
                "ts_utc": ob._utc_now_iso(),
                "transport": "durable_inbox",
                "http_status": http_status,
                "error": str(error),
                "status": "queued",
            }
            if idem_key:
                payload["idempotency_key"] = idem_key
            if sup_id:
                payload["supersedes_id"] = sup_id
            ob._atomic_write_json(sentinel_path, payload)

    ops_parent = target_dir.parent if target_dir.name == "bus_inbox" else None
    if existing_path is not None:
        dedup_id = existing_msg_id or msg_id
        _emit_cell_decision_effect(
            action="write_durable_inbox_sentinel",
            consumer_id="org_bus.inbox_writer_consumer",
            activation_mechanism="scripts/org_bus.py:write_durable_inbox_sentinel",
            before="already_queued",
            after=f"deduplicated:{dedup_id}",
            receipt_id=dedup_id,
            effective=False,
            crashed=False,
            ops_dir=ops_parent,
            detail={"idempotency_hit": True},
        )
        return existing_path

    assert sentinel_path is not None
    _emit_cell_decision_effect(
        action="write_durable_inbox_sentinel",
        consumer_id="org_bus.inbox_writer_consumer",
        activation_mechanism="scripts/org_bus.py:write_durable_inbox_sentinel",
        before="undelivered",
        after=f"queued:{msg_id}",
        receipt_id=msg_id,
        effective=True,
        crashed=False,
        ops_dir=ops_parent,
        detail={"idempotency_hit": False},
    )
    return sentinel_path


def read_durable_inbox(
    cid: str,
    *,
    inbox_dir: pathlib.Path | str | None = None,
    mark_seen: bool = False,
    full: bool = False,
    ack: bool = False,
    mark_notified: bool = False,
) -> list[dict[str, Any]]:
    """Read durable inbox sentinels for `cid` (sorted by filename) with lock-protected lifecycle transitions."""
    ob = get_org_bus()
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        return []
    target_dir = ob._resolve_bus_inbox_dir(inbox_dir)
    if not target_dir.is_dir():
        return []
    safe_cid = re.sub(r"[^A-Za-z0-9._-]+", "_", clean_cid)[:64] or "default"
    messages: list[dict[str, Any]] = []
    with ob._manifest_file_lock(target_dir / f".{safe_cid}.inbox.lock"):
        for p in sorted(target_dir.glob("*.json")):
            if not p.is_file():
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            if str(data.get("conversation_id") or "").strip() != clean_cid:
                continue
            raw_st = str(data.get("status") or "").strip().lower()
            allowed_states = _DURABLE_PENDING_STATES if (ack and full) else _DURABLE_SCAN_STATES
            if raw_st not in allowed_states:
                continue
            entry = dict(data)
            entry["inbox_path"] = str(p)
            now_utc = datetime.now(timezone.utc).isoformat()
            new_status: str | None = None
            updated = dict(data)
            if ack:
                new_status = "acknowledged"
                if not updated.get("delivered_utc"):
                    updated["delivered_utc"] = now_utc
                updated["acknowledged_utc"] = now_utc
            elif full or mark_seen:
                new_status = "delivered"
                updated["delivered_utc"] = now_utc
            elif mark_notified and raw_st in {"queued", "unread"}:
                new_status = "notified"
                updated["notified_utc"] = now_utc

            if new_status is not None:
                entry["status"] = new_status
                updated["status"] = new_status
                for ts_key in ("notified_utc", "delivered_utc", "acknowledged_utc"):
                    if ts_key in updated:
                        entry[ts_key] = updated[ts_key]
                try:
                    ob._atomic_write_json(p, updated)
                except OSError:
                    pass
            messages.append(entry)
    _emit_cell_decision_effect(
        action="read_durable_inbox",
        consumer_id="org_bus.inbox_reader_consumer",
        activation_mechanism="scripts/org_bus.py:read_durable_inbox",
        before="queued",
        after=f"read:{len(messages)}:ack={ack}:full={full}",
        receipt_id=f"inbox_read:{clean_cid}:{len(messages)}",
        effective=bool(messages),
        crashed=False,
        ops_dir=target_dir.parent if target_dir.name == "bus_inbox" else None,
    )
    return messages


def check_durable_inbox_wake(
    cid: str,
    *,
    inbox_dir: pathlib.Path | str | None = None,
) -> list[dict[str, Any]]:
    """Peek queued durable inbox wake sentinels for `cid` without mutating them."""
    ob = get_org_bus()
    return ob.read_durable_inbox(cid, inbox_dir=inbox_dir, mark_seen=False)


def scan_durable_inbox(
    *,
    inbox_dir: pathlib.Path | str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Scan durable inbox directory once and group queued entries by conversation_id."""
    ob = get_org_bus()
    target_dir = ob._resolve_bus_inbox_dir(inbox_dir)
    if not target_dir.is_dir():
        return {}
    grouped: dict[str, list[dict[str, Any]]] = {}
    try:
        entries = sorted(target_dir.glob("*.json"))
    except OSError:
        return {}
    for p in entries:
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        if str(data.get("status") or "").strip().lower() not in _DURABLE_SCAN_STATES:
            continue
        cid = str(data.get("conversation_id") or "").strip()
        if not cid:
            continue
        entry = dict(data)
        entry["inbox_path"] = str(p)
        grouped.setdefault(cid, []).append(entry)
    _emit_cell_decision_effect(
        action="scan_durable_inbox",
        consumer_id="org_bus.inbox_scanner_consumer",
        activation_mechanism="scripts/org_bus.py:scan_durable_inbox",
        before="unscanned",
        after=f"scanned:{len(grouped)}_cids",
        receipt_id=f"inbox_scan:{len(grouped)}",
        effective=bool(grouped),
        crashed=False,
        ops_dir=target_dir.parent if target_dir.name == "bus_inbox" else None,
    )
    return grouped


def consume_durable_inbox(
    cid: str,
    *,
    inbox_dir: pathlib.Path | str | None = None,
) -> list[dict[str, Any]]:
    """Read and acknowledge queued durable inbox sentinels for `cid` as delivered."""
    ob = get_org_bus()
    return ob.read_durable_inbox(cid, inbox_dir=inbox_dir, mark_seen=True)


def consume_unread_inbox(
    cid: str,
    ops_dir: pathlib.Path | str | None = None,
    *,
    ack: bool = True,
) -> list[dict[str, Any]]:
    """Read and optionally acknowledge unread `.ops/bus_inbox/<cid>_*.json` records."""
    ob = get_org_bus()
    inbox_dir = (pathlib.Path(ops_dir) / "bus_inbox") if ops_dir is not None else None
    return ob.read_durable_inbox(cid, inbox_dir=inbox_dir, mark_seen=ack)


def register_subparser(sub: Any, org_bus_mod: Any) -> None:
    """Register `send` and `inbox` subparsers on `sub`."""
    p_send = sub.add_parser("send", allow_abbrev=False, help="Send a direct message to an active conversation")
    p_send.add_argument("cid_pos", nargs="?", default="", help="Target conversation ID")
    p_send.add_argument("--conversation-id", "--cid", dest="conversation_id", default="", help="Target conversation ID")
    p_send.add_argument("--msg", default="", help="Message text to send")
    p_send.add_argument("--message", default="", help="Alias for --msg")
    p_send.add_argument("--dry-run", action="store_true", help="Validate arguments and print payload without sending")
    p_send.add_argument("--file-inbox", dest="file_inbox", action="store_true", default=None, help="Allow durable file-inbox fallback on HTTP 404 (exit 0 when queued)")
    p_send.add_argument("--no-file-inbox", dest="file_inbox", action="store_false", help="Disable durable file-inbox fallback on HTTP 404")
    p_send.set_defaults(func=org_bus_mod.cmd_send)

    p_inbox = sub.add_parser("inbox", allow_abbrev=False, help="Read or acknowledge queued durable inbox messages")
    p_inbox.add_argument("--cid", "--conversation-id", dest="conversation_id", required=True, help="Target conversation ID")
    p_inbox.add_argument("--full", action="store_true", help="Return full message bodies and mark as delivered")
    p_inbox.add_argument("--ack", action="store_true", help="Mark queued/delivered entries as acknowledged")
    p_inbox.add_argument("--json", action="store_true", help="Output JSON summary")
    p_inbox.add_argument("--inbox-dir", default="", help="Override durable inbox directory")
    p_inbox.set_defaults(func=org_bus_mod.cmd_inbox)


def verify_durable_inbox_wal_contention(
    *,
    db_path: pathlib.Path | str | None = None,
    writer_threads: int = 8,
    reader_threads: int = 4,
    writes_per_thread: int = 12,
    busy_timeout_ms: int = 5000,
    retry_backoff_ms: float = 5.0,
    retry_attempts: int = 20,
    synchronous: str = "NORMAL",
    hold_exclusive_lock_ms: int = 0,
    ops_dir: pathlib.Path | str | None = None,
) -> Any:
    """Run the SQLite-WAL contention crucible and emit a decision-effect receipt."""
    from .sqlite_wal_contention_crucible import run_sqlite_wal_contention_crucible

    receipt = run_sqlite_wal_contention_crucible(
        db_path=db_path,
        writer_threads=writer_threads,
        reader_threads=reader_threads,
        writes_per_thread=writes_per_thread,
        busy_timeout_ms=busy_timeout_ms,
        retry_backoff_ms=retry_backoff_ms,
        retry_attempts=retry_attempts,
        synchronous=synchronous,
        hold_exclusive_lock_ms=hold_exclusive_lock_ms,
    )
    _emit_cell_decision_effect(
        action="verify_durable_inbox_wal_contention",
        consumer_id="org_bus.wal_contention_crucible_consumer",
        activation_mechanism="fractalpus/bus_cells/durable_inbox_cell.py:verify_durable_inbox_wal_contention",
        before=f"expected:{receipt.expected_rows}",
        after=f"committed:{receipt.committed_rows}:lock_timeouts={receipt.lock_timeouts}:passed={receipt.passed}",
        receipt_id=f"wal_crucible:{receipt.writer_threads}x{receipt.writes_per_thread}:{receipt.committed_rows}",
        effective=receipt.passed,
        crashed=not receipt.passed,
        ops_dir=ops_dir,
        detail={
            "journal_mode": receipt.journal_mode,
            "p95_ms": receipt.p95_ms,
            "p99_ms": receipt.p99_ms,
            "lock_timeouts": receipt.lock_timeouts,
        },
    )
    return receipt


def verify_durable_inbox_crash_recovery(
    *,
    inbox_dir: pathlib.Path | str | None = None,
    conversation_id: str = "gr2-recovery-verifier",
    sender_threads: int = 4,
    messages_per_sender: int = 8,
    inject_crash_faults: bool = True,
    replay_duplicates: int = 2,
    ops_dir: pathlib.Path | str | None = None,
) -> Any:
    """Run the durable-inbox burst ordering & crash-recovery verifier and emit a decision-effect receipt."""
    from .durable_inbox_recovery_verifier import run_durable_inbox_recovery_verifier

    receipt = run_durable_inbox_recovery_verifier(
        inbox_dir=inbox_dir,
        conversation_id=conversation_id,
        sender_threads=sender_threads,
        messages_per_sender=messages_per_sender,
        inject_crash_faults=inject_crash_faults,
        replay_duplicates=replay_duplicates,
    )
    _emit_cell_decision_effect(
        action="verify_durable_inbox_crash_recovery",
        consumer_id="org_bus.durable_inbox_recovery_consumer",
        activation_mechanism="fractalpus/bus_cells/durable_inbox_cell.py:verify_durable_inbox_crash_recovery",
        before=f"expected:{receipt.expected_messages}",
        after=(
            f"delivered:{receipt.delivered_messages}:missing={receipt.missing_count}"
            f":dups={receipt.duplicate_count}:passed={receipt.passed}"
        ),
        receipt_id=f"inbox_recovery:{receipt.delivery_digest[:16]}",
        effective=receipt.passed,
        crashed=not receipt.passed,
        ops_dir=ops_dir,
        detail={
            "sender_threads": receipt.sender_threads,
            "messages_per_sender": receipt.messages_per_sender,
            "crash_artifacts_injected": receipt.crash_artifacts_injected,
            "replays_suppressed": receipt.replays_suppressed,
            "delivery_digest": receipt.delivery_digest,
        },
    )
    return receipt
