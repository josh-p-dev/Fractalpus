"""Durable-inbox burst ordering and zero-drop crash-recovery verifier."""
from __future__ import annotations

import dataclasses
import hashlib
import importlib
import json
import pathlib
import re
import tempfile
import threading
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

from . import durable_inbox_cell

MESSAGE_LOSS_DETECTED = "MESSAGE_LOSS_DETECTED"
DUPLICATE_DELIVERY_DETECTED = "DUPLICATE_DELIVERY_DETECTED"
ORDER_VIOLATION_DETECTED = "ORDER_VIOLATION_DETECTED"
DIGEST_MISMATCH = "DIGEST_MISMATCH"


@dataclasses.dataclass(frozen=True)
class DurableInboxRecoveryReceipt:
    """Receipt returned by `run_durable_inbox_recovery_verifier`."""

    inbox_dir: str
    conversation_id: str
    sender_threads: int
    messages_per_sender: int
    expected_messages: int
    delivered_messages: int
    missing_count: int
    duplicate_count: int
    order_violations: int
    crash_artifacts_injected: int
    replays_attempted: int
    replays_suppressed: int
    delivery_digest: str
    duration_ms: float
    passed: bool
    error_codes: tuple[str, ...]
    diagnostics: tuple[str, ...]
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a JSON-compatible dictionary."""
        return {
            "inbox_dir": self.inbox_dir,
            "conversation_id": self.conversation_id,
            "sender_threads": self.sender_threads,
            "messages_per_sender": self.messages_per_sender,
            "expected_messages": self.expected_messages,
            "delivered_messages": self.delivered_messages,
            "missing_count": self.missing_count,
            "duplicate_count": self.duplicate_count,
            "order_violations": self.order_violations,
            "crash_artifacts_injected": self.crash_artifacts_injected,
            "replays_attempted": self.replays_attempted,
            "replays_suppressed": self.replays_suppressed,
            "delivery_digest": self.delivery_digest,
            "duration_ms": self.duration_ms,
            "passed": self.passed,
            "error_codes": list(self.error_codes),
            "diagnostics": list(self.diagnostics),
            "timestamp_utc": self.timestamp_utc,
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ensure_org_bus_loaded() -> None:
    if durable_inbox_cell.get_org_bus() is None:
        importlib.import_module("scripts.org_bus")


def compute_delivery_order_digest(message_ids: Sequence[str]) -> str:
    """Return deterministic SHA-384 hex digest over the ordered `message_ids` sequence."""
    canonical = json.dumps(list(message_ids), separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha384(canonical.encode("utf-8")).hexdigest()


def verify_delivery_order_and_digest(
    expected_ids: Sequence[str],
    delivered_ids: Sequence[str],
    *,
    expected_digest: str | None = None,
) -> tuple[bool, tuple[str, ...], tuple[str, ...], str]:
    """Fail-closed verifier for message loss, duplicate delivery, reordering, and digest mismatch."""
    expected = list(expected_ids)
    delivered = list(delivered_ids)
    actual_digest = compute_delivery_order_digest(delivered)
    error_codes: list[str] = []
    diagnostics: list[str] = []

    expected_set = set(expected)
    seen: set[str] = set()
    duplicates: list[str] = []
    for mid in delivered:
        if mid in seen:
            duplicates.append(mid)
        else:
            seen.add(mid)

    missing = [mid for mid in expected if mid not in seen]
    if missing:
        error_codes.append(MESSAGE_LOSS_DETECTED)
        diagnostics.append(f"missing {len(missing)} message(s): {missing[:5]}")

    if duplicates:
        error_codes.append(DUPLICATE_DELIVERY_DETECTED)
        diagnostics.append(f"duplicate {len(duplicates)} delivery(ies): {duplicates[:5]}")

    if not missing and not duplicates:
        delivered_filtered = [mid for mid in delivered if mid in expected_set]
        if delivered_filtered != expected:
            error_codes.append(ORDER_VIOLATION_DETECTED)
            diagnostics.append("delivered FIFO order does not match expected order")

    if expected_digest is not None and actual_digest != expected_digest:
        error_codes.append(DIGEST_MISMATCH)
        diagnostics.append(
            f"SHA-384 digest mismatch: expected={expected_digest[:16]}... actual={actual_digest[:16]}..."
        )

    return (not error_codes, tuple(error_codes), tuple(diagnostics), actual_digest)


def inject_crash_fault_artifacts(
    target_dir: pathlib.Path,
    safe_cid: str,
) -> int:
    """Write realistic mid-write crash artifacts into `target_dir` and return count injected."""
    target_dir.mkdir(parents=True, exist_ok=True)
    artifacts = {
        f"{safe_cid}_9999999999999999999_truncated.json": '{"message_id": "partial_crash", "conversation_id": "',
        f"{safe_cid}_9999999999999999999_leftover.json.tmp": '{"tmp": true, "incomplete":',
        f"{safe_cid}_9999999999999999999_corrupt.json": "{not valid json!!!",
        f".{safe_cid}.stale_orphan.inbox.lock": "stale-lock-pid-0",
    }
    for name, body in artifacts.items():
        (target_dir / name).write_text(body, encoding="utf-8")
    return len(artifacts)


def _check_per_sender_fifo(delivered_ids: Sequence[str]) -> int:
    """Count per-sender causal sequence inversions for `s{sender}_m{seq}` message IDs."""
    last_seq: dict[str, int] = {}
    violations = 0
    pat = re.compile(r"^(.+)_s(\d+)_m(\d+)$")
    for mid in delivered_ids:
        m = pat.match(mid)
        if not m:
            continue
        sender = m.group(2)
        seq = int(m.group(3))
        prev = last_seq.get(sender)
        if prev is not None and seq <= prev:
            violations += 1
        last_seq[sender] = seq
    return violations


def run_durable_inbox_recovery_verifier(
    *,
    inbox_dir: pathlib.Path | str | None = None,
    conversation_id: str = "gr2-recovery-verifier",
    sender_threads: int = 4,
    messages_per_sender: int = 8,
    inject_crash_faults: bool = True,
    replay_duplicates: int = 2,
) -> DurableInboxRecoveryReceipt:
    """Execute concurrent burst delivery, crash-fault injection, and idempotent replay verification."""
    if sender_threads < 1:
        raise ValueError("sender_threads must be >= 1")
    if messages_per_sender < 1:
        raise ValueError("messages_per_sender must be >= 1")
    if replay_duplicates < 0:
        raise ValueError("replay_duplicates must be >= 0")

    _ensure_org_bus_loaded()
    started = time.perf_counter()
    clean_cid = str(conversation_id or "").strip() or "gr2-recovery-verifier"
    safe_cid = re.sub(r"[^A-Za-z0-9._-]+", "_", clean_cid)[:64] or "default"

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if inbox_dir is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="fp_gr2_inbox_")
        target_dir = pathlib.Path(temp_dir.name)
    else:
        target_dir = pathlib.Path(inbox_dir)
        target_dir.mkdir(parents=True, exist_ok=True)

    try:
        expected_ids: list[str] = []
        id_to_idem: dict[str, str] = {}
        for sid in range(sender_threads):
            for seq in range(messages_per_sender):
                mid = f"{safe_cid}_s{sid}_m{seq}"
                expected_ids.append(mid)
                id_to_idem[mid] = f"idem_{mid}"

        barrier = threading.Barrier(sender_threads)
        write_errors: list[str] = []
        err_lock = threading.Lock()

        def _sender(sid: int) -> None:
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                return
            for seq in range(messages_per_sender):
                mid = f"{safe_cid}_s{sid}_m{seq}"
                try:
                    durable_inbox_cell.write_durable_inbox_sentinel(
                        clean_cid,
                        f"payload:{mid}",
                        error="simulated_404_burst",
                        http_status=404,
                        inbox_dir=target_dir,
                        message_id=mid,
                        idempotency_key=id_to_idem[mid],
                    )
                except (OSError, ValueError, TypeError, RuntimeError) as exc:  # pragma: no cover - surfaced in receipt
                    with err_lock:
                        write_errors.append(f"{mid}: {exc}")

        threads = [
            threading.Thread(target=_sender, args=(sid,), name=f"gr2-sender-{sid}")
            for sid in range(sender_threads)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        replays_attempted = 0
        replays_suppressed = 0
        if replay_duplicates > 0 and expected_ids:
            sample = expected_ids[: min(replay_duplicates, len(expected_ids))]
            for mid in sample:
                replays_attempted += 1
                durable_inbox_cell.write_durable_inbox_sentinel(
                    clean_cid,
                    f"replay_by_id:{mid}",
                    error="simulated_replay_id",
                    http_status=404,
                    inbox_dir=target_dir,
                    message_id=mid,
                )
                replays_attempted += 1
                durable_inbox_cell.write_durable_inbox_sentinel(
                    clean_cid,
                    f"replay_by_idem:{mid}",
                    error="simulated_replay_idem",
                    http_status=404,
                    inbox_dir=target_dir,
                    message_id=f"{mid}_alt",
                    idempotency_key=id_to_idem[mid],
                )
                replays_suppressed += 2

        crash_injected = 0
        if inject_crash_faults:
            crash_injected = inject_crash_fault_artifacts(target_dir, safe_cid)

        scanned = durable_inbox_cell.scan_durable_inbox(inbox_dir=target_dir)
        scanned_count = len(scanned.get(clean_cid, []))

        delivered_entries = durable_inbox_cell.consume_durable_inbox(
            clean_cid,
            inbox_dir=target_dir,
        )
        delivered_ids = [str(e.get("message_id") or "") for e in delivered_entries]
        delivery_digest = compute_delivery_order_digest(delivered_ids)

        expected_set = set(expected_ids)
        seen: set[str] = set()
        duplicate_count = 0
        for mid in delivered_ids:
            if mid in seen:
                duplicate_count += 1
            else:
                seen.add(mid)
        missing_count = sum(1 for mid in expected_ids if mid not in seen)
        extra_count = sum(1 for mid in seen if mid not in expected_set)
        order_violations = _check_per_sender_fifo(delivered_ids)

        error_codes: list[str] = []
        diagnostics: list[str] = list(write_errors)
        if missing_count > 0 or scanned_count < len(expected_ids):
            error_codes.append(MESSAGE_LOSS_DETECTED)
            diagnostics.append(
                f"missing={missing_count} scanned={scanned_count} expected={len(expected_ids)}"
            )
        if duplicate_count > 0 or extra_count > 0:
            error_codes.append(DUPLICATE_DELIVERY_DETECTED)
            diagnostics.append(f"duplicates={duplicate_count} extra={extra_count}")
        if order_violations > 0:
            error_codes.append(ORDER_VIOLATION_DETECTED)
            diagnostics.append(f"per_sender_order_violations={order_violations}")

        duration_ms = round((time.perf_counter() - started) * 1000.0, 3)
        passed = not error_codes and not write_errors
        return DurableInboxRecoveryReceipt(
            inbox_dir=str(target_dir),
            conversation_id=clean_cid,
            sender_threads=sender_threads,
            messages_per_sender=messages_per_sender,
            expected_messages=len(expected_ids),
            delivered_messages=len(delivered_ids),
            missing_count=missing_count,
            duplicate_count=duplicate_count,
            order_violations=order_violations,
            crash_artifacts_injected=crash_injected,
            replays_attempted=replays_attempted,
            replays_suppressed=replays_suppressed,
            delivery_digest=delivery_digest,
            duration_ms=duration_ms,
            passed=passed,
            error_codes=tuple(error_codes),
            diagnostics=tuple(diagnostics),
            timestamp_utc=_utc_now_iso(),
        )
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()
