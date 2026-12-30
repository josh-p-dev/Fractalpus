"""Live multi-seat Canon Law 1 cross-session purity & zero-focus-steal monitor.

Streams cross-session hardware-input action envelopes and Desktop-1
foreground-window invariance samples across arbitrary concurrent seats with
zero hardcoded seat ceilings. Chains cryptographic SHA-256 receipts over every
event and immediately quarantines any seat that attempts a banned Canon Law 1
hollowing shortcut, uses a banned backend, or triggers a Desktop-1 focus steal.

Hard Privacy Rail: sanitizes secrets and machine-local user-home paths from
every receipt summary and rejects raw secrets, user-home paths, or ``..``
traversal in ``capture_ref``.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.canon_law_runtime_auditor import (
    _ALL_BANNED_PATTERNS,
    redact_secrets,
)
from fractalpus.ghost_hands.input_purity_gate import (
    _BANNED_SHORTCUT_PATTERNS,
    BANNED_BACKENDS,
    INPUT_PURITY_EXIT_CODE,
    VALID_HARDWARE_ACTIONS,
    VALID_HARDWARE_BACKENDS,
)
from fractalpus.ghost_hands.purity_auditor import (
    EXTENDED_VALID_HARDWARE_BACKENDS,
    GENESIS_PREV_HASH,
)

__all__ = [
    "GENESIS_PREV_HASH",
    "INPUT_PURITY_EXIT_CODE",
    "ChainVerificationResult",
    "ContinuousPurityMonitor",
    "MonitorSnapshot",
    "PurityReceipt",
    "QuarantineRecord",
    "compute_purity_receipt_hash",
    "monitor_stream_file",
    "sanitize_privacy_text",
    "verify_chain",
    "verify_chain_file",
]

_USER_HOME_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"[A-Za-z]:[/\\]Users[/\\][^/\\\s\"']+"),
    re.compile(r"/Users/[^/\s\"']+"),
    re.compile(r"/home/[^/\s\"']+"),
)

_COMBINED_BANNED_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = tuple(
    dict.fromkeys((*_BANNED_SHORTCUT_PATTERNS, *_ALL_BANNED_PATTERNS))
)

_ALLOWED_HARDWARE_BACKENDS: frozenset[str] = VALID_HARDWARE_BACKENDS | EXTENDED_VALID_HARDWARE_BACKENDS
_PAYLOAD_SUMMARY_LIMIT = 240


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sanitize_privacy_text(text: str) -> str:
    """Redact secrets and machine-local user-home paths from ``text``."""
    sanitized = redact_secrets(text)
    for pattern in _USER_HOME_PATH_PATTERNS:
        sanitized = pattern.sub("[REDACTED_USER_PATH]", sanitized)
    return sanitized


def _has_user_home_path(text: str) -> bool:
    return any(pattern.search(text) is not None for pattern in _USER_HOME_PATH_PATTERNS)


def _has_parent_traversal(ref: str) -> bool:
    normalized = ref.replace("\\", "/")
    return ".." in normalized.split("/")


def _validate_capture_ref(capture_ref: str | None) -> tuple[str | None, list[str]]:
    if capture_ref is None:
        return None, []
    ref = str(capture_ref).strip()
    if not ref:
        return None, []
    violations: list[str] = []
    if redact_secrets(ref) != ref:
        violations.append("PRIVACY_SECRET_IN_CAPTURE_REF")
    if _has_user_home_path(ref):
        violations.append("PRIVACY_USER_PATH_IN_CAPTURE_REF")
    if _has_parent_traversal(ref):
        violations.append("PRIVACY_PATH_TRAVERSAL")
    if violations:
        return sanitize_privacy_text(ref), violations
    return ref, []


def _iter_strings(obj: Any) -> Iterable[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, Mapping):
        for key, value in obj.items():
            if isinstance(key, str):
                yield key
            yield from _iter_strings(value)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for item in obj:
            yield from _iter_strings(item)


def _scan_banned_text(obj: Any) -> list[str]:
    hits: list[str] = []
    seen: set[str] = set()
    for text in _iter_strings(obj):
        for code, pattern, label in _COMBINED_BANNED_PATTERNS:
            if label in seen:
                continue
            if pattern.search(text):
                seen.add(label)
                hits.append(f"{code}:{label}")
    return hits


def _canonical_receipt_fields(
    *,
    seq: int,
    prev_hash: str,
    seat_id: str,
    session_id: str,
    event_kind: str,
    timestamp_utc: str,
    ok: bool,
    violations: Sequence[str],
    focus_steal_count: int,
    payload_summary: str,
    capture_ref: str | None,
    verification_level: str,
) -> dict[str, Any]:
    return {
        "seq": seq,
        "prev_hash": prev_hash,
        "seat_id": seat_id,
        "session_id": session_id,
        "event_kind": event_kind,
        "timestamp_utc": timestamp_utc,
        "ok": ok,
        "violations": list(violations),
        "focus_steal_count": focus_steal_count,
        "payload_summary": payload_summary,
        "capture_ref": capture_ref,
        "verification_level": verification_level,
    }


def compute_purity_receipt_hash(fields: Mapping[str, Any], prev_hash: str = GENESIS_PREV_HASH) -> str:
    """Compute SHA-256 over canonical JSON of purity receipt fields + ``prev_hash``."""
    payload = {k: v for k, v in fields.items() if k != "receipt_hash"}
    payload["prev_hash"] = prev_hash
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class PurityReceipt:
    """Immutable, SHA-256 hash-chained purity event receipt."""

    seq: int
    prev_hash: str
    receipt_hash: str
    seat_id: str
    session_id: str
    event_kind: str
    timestamp_utc: str
    ok: bool
    violations: tuple[str, ...]
    focus_steal_count: int
    payload_summary: str
    capture_ref: str | None
    verification_level: str

    def to_dict(self) -> dict[str, Any]:
        fields = _canonical_receipt_fields(
            seq=self.seq,
            prev_hash=self.prev_hash,
            seat_id=self.seat_id,
            session_id=self.session_id,
            event_kind=self.event_kind,
            timestamp_utc=self.timestamp_utc,
            ok=self.ok,
            violations=self.violations,
            focus_steal_count=self.focus_steal_count,
            payload_summary=self.payload_summary,
            capture_ref=self.capture_ref,
            verification_level=self.verification_level,
        )
        fields["receipt_hash"] = self.receipt_hash
        return fields

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PurityReceipt:
        raw_violations = data.get("violations", ())
        if isinstance(raw_violations, Sequence) and not isinstance(raw_violations, (str, bytes)):
            violations = tuple(str(v) for v in raw_violations)
        else:
            violations = ()
        capture_ref_raw = data.get("capture_ref")
        return cls(
            seq=int(data.get("seq", 0)),
            prev_hash=str(data.get("prev_hash", "")),
            receipt_hash=str(data.get("receipt_hash", "")),
            seat_id=str(data.get("seat_id", "")),
            session_id=str(data.get("session_id", "")),
            event_kind=str(data.get("event_kind", "")),
            timestamp_utc=str(data.get("timestamp_utc", "")),
            ok=bool(data.get("ok", False)),
            violations=violations,
            focus_steal_count=int(data.get("focus_steal_count", 0)),
            payload_summary=str(data.get("payload_summary", "")),
            capture_ref=str(capture_ref_raw) if capture_ref_raw is not None else None,
            verification_level=str(data.get("verification_level", "unit_verified")),
        )


@dataclass(frozen=True)
class QuarantineRecord:
    """Immutable record emitted when a seat is quarantined."""

    seat_id: str
    session_id: str
    reason: str
    violations: tuple[str, ...]
    trigger_seq: int
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "session_id": self.session_id,
            "reason": self.reason,
            "violations": list(self.violations),
            "trigger_seq": self.trigger_seq,
            "timestamp_utc": self.timestamp_utc,
        }


@dataclass(frozen=True)
class ChainVerificationResult:
    """Outcome of verifying a SHA-256 purity receipt chain."""

    ok: bool
    exit_code: int
    receipt_count: int
    broken_at_seq: int | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "receipt_count": self.receipt_count,
            "broken_at_seq": self.broken_at_seq,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class MonitorSnapshot:
    """Immutable summary snapshot of the continuous purity monitor."""

    ok: bool
    exit_code: int
    total_receipts: int
    seats_seen: tuple[str, ...]
    quarantined_seats: tuple[str, ...]
    total_violations: int
    total_focus_steals: int
    head_hash: str
    verification_level: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "total_receipts": self.total_receipts,
            "seats_seen": list(self.seats_seen),
            "quarantined_seats": list(self.quarantined_seats),
            "total_violations": self.total_violations,
            "total_focus_steals": self.total_focus_steals,
            "head_hash": self.head_hash,
            "verification_level": self.verification_level,
        }


def verify_chain(receipts: Sequence[PurityReceipt | Mapping[str, Any]]) -> ChainVerificationResult:
    """Verify sequence continuity, ``prev_hash`` links, and SHA-256 digests."""
    if not receipts:
        return ChainVerificationResult(
            ok=True,
            exit_code=0,
            receipt_count=0,
            broken_at_seq=None,
            reason="empty chain",
        )

    expected_prev = GENESIS_PREV_HASH
    for idx, raw in enumerate(receipts, start=1):
        receipt = raw if isinstance(raw, PurityReceipt) else PurityReceipt.from_dict(raw)
        if receipt.seq != idx:
            return ChainVerificationResult(
                ok=False,
                exit_code=INPUT_PURITY_EXIT_CODE,
                receipt_count=len(receipts),
                broken_at_seq=idx,
                reason=f"sequence mismatch at index {idx}: got seq={receipt.seq}",
            )
        if receipt.prev_hash != expected_prev:
            return ChainVerificationResult(
                ok=False,
                exit_code=INPUT_PURITY_EXIT_CODE,
                receipt_count=len(receipts),
                broken_at_seq=idx,
                reason=f"prev_hash mismatch at seq={idx}",
            )
        expected_hash = compute_purity_receipt_hash(receipt.to_dict(), receipt.prev_hash)
        if receipt.receipt_hash != expected_hash:
            return ChainVerificationResult(
                ok=False,
                exit_code=INPUT_PURITY_EXIT_CODE,
                receipt_count=len(receipts),
                broken_at_seq=idx,
                reason=f"receipt_hash mismatch at seq={idx}",
            )
        expected_prev = receipt.receipt_hash

    return ChainVerificationResult(
        ok=True,
        exit_code=0,
        receipt_count=len(receipts),
        broken_at_seq=None,
        reason="chain verified",
    )


class ContinuousPurityMonitor:
    """Thread-safe, unbounded multi-seat Canon Law 1 continuous purity monitor."""

    def __init__(self, *, verification_level: str = "unit_verified") -> None:
        self._verification_level = verification_level
        self._lock = threading.Lock()
        self._prev_hash: str = GENESIS_PREV_HASH
        self._receipts: list[PurityReceipt] = []
        self._seats_seen: set[str] = set()
        self._quarantined: dict[str, QuarantineRecord] = {}
        self._baseline_focus: dict[str, tuple[Any, Any, str]] = {}
        self._total_violations: int = 0
        self._total_focus_steals: int = 0

    def _append_receipt_locked(
        self,
        *,
        seat_id: str,
        session_id: str,
        event_kind: str,
        violations: Sequence[str],
        focus_steal_count: int,
        payload_summary: str,
        capture_ref: str | None,
        timestamp_utc: str | None = None,
        quarantine_reason: str | None = None,
    ) -> PurityReceipt:
        ts = timestamp_utc or _utc_now_iso()
        seq = len(self._receipts) + 1
        unique_violations = tuple(dict.fromkeys(violations))
        ok = len(unique_violations) == 0 and focus_steal_count == 0
        sanitized_summary = sanitize_privacy_text(payload_summary)[:_PAYLOAD_SUMMARY_LIMIT]

        fields = _canonical_receipt_fields(
            seq=seq,
            prev_hash=self._prev_hash,
            seat_id=seat_id,
            session_id=session_id,
            event_kind=event_kind,
            timestamp_utc=ts,
            ok=ok,
            violations=unique_violations,
            focus_steal_count=focus_steal_count,
            payload_summary=sanitized_summary,
            capture_ref=capture_ref,
            verification_level=self._verification_level,
        )
        receipt_hash = compute_purity_receipt_hash(fields, self._prev_hash)
        receipt = PurityReceipt(
            seq=seq,
            prev_hash=self._prev_hash,
            receipt_hash=receipt_hash,
            seat_id=seat_id,
            session_id=session_id,
            event_kind=event_kind,
            timestamp_utc=ts,
            ok=ok,
            violations=unique_violations,
            focus_steal_count=focus_steal_count,
            payload_summary=sanitized_summary,
            capture_ref=capture_ref,
            verification_level=self._verification_level,
        )
        self._receipts.append(receipt)
        self._prev_hash = receipt_hash
        self._seats_seen.add(seat_id)
        self._total_violations += len(unique_violations)
        self._total_focus_steals += max(0, focus_steal_count)

        if not ok and quarantine_reason and seat_id not in self._quarantined:
            self._quarantined[seat_id] = QuarantineRecord(
                seat_id=seat_id,
                session_id=session_id,
                reason=quarantine_reason,
                violations=unique_violations,
                trigger_seq=seq,
                timestamp_utc=ts,
            )
        return receipt

    def record_action(
        self,
        seat_id: str,
        session_id: str,
        action: str,
        *,
        backend: str | None = None,
        command: str | Sequence[str] | None = None,
        payload: Mapping[str, Any] | None = None,
        capture_ref: str | None = None,
        focus_steal_count: int = 0,
        timestamp_utc: str | None = None,
    ) -> PurityReceipt:
        """Record a cross-session action envelope and quarantine on violations."""
        violations: list[str] = []
        quarantine_reason: str | None = None

        action_norm = str(action).strip().lower()
        if action_norm and action_norm not in VALID_HARDWARE_ACTIONS:
            violations.append(f"INVALID_HARDWARE_ACTION:{action_norm}")

        if backend is not None:
            backend_norm = str(backend).strip().lower()
            if backend_norm in BANNED_BACKENDS:
                violations.append(f"BANNED_BACKEND:{backend_norm}")
                quarantine_reason = f"banned backend '{backend_norm}'"
            elif backend_norm and backend_norm not in _ALLOWED_HARDWARE_BACKENDS:
                violations.append(f"UNRECOGNIZED_BACKEND:{backend_norm}")

        scan_targets: list[Any] = [action]
        if command is not None:
            scan_targets.append(
                command if isinstance(command, str) else " ".join(str(p) for p in command)
            )
        if payload is not None:
            scan_targets.append(payload)

        shortcut_hits = _scan_banned_text(scan_targets)
        if shortcut_hits:
            violations.extend(shortcut_hits)
            quarantine_reason = quarantine_reason or f"banned Canon Law 1 shortcut ({shortcut_hits[0]})"

        safe_ref, ref_violations = _validate_capture_ref(capture_ref)
        violations.extend(ref_violations)

        if focus_steal_count > 0:
            violations.append("DESKTOP1_FOCUS_STEAL")
            quarantine_reason = quarantine_reason or f"Desktop-1 focus steal count={focus_steal_count}"

        summary_parts = [f"action={action_norm or 'unknown'}"]
        if backend is not None:
            summary_parts.append(f"backend={backend}")
        if command is not None:
            cmd_str = command if isinstance(command, str) else " ".join(str(p) for p in command)
            summary_parts.append(f"cmd={cmd_str}")
        payload_summary = " ".join(summary_parts)

        with self._lock:
            return self._append_receipt_locked(
                seat_id=seat_id,
                session_id=session_id,
                event_kind="action",
                violations=violations,
                focus_steal_count=max(0, int(focus_steal_count)),
                payload_summary=payload_summary,
                capture_ref=safe_ref,
                timestamp_utc=timestamp_utc,
                quarantine_reason=quarantine_reason,
            )

    def record_focus_sample(
        self,
        seat_id: str,
        session_id: str,
        *,
        hwnd: int | str | None = None,
        pid: int | None = None,
        title: str | None = None,
        focus_steal_count: int = 0,
        is_baseline: bool = False,
        capture_ref: str | None = None,
        timestamp_utc: str | None = None,
    ) -> PurityReceipt:
        """Record a Desktop-1 foreground-window invariance sample."""
        title_str = str(title) if title is not None else ""
        identity = (hwnd, pid, title_str)
        violations: list[str] = []
        steal_count = max(0, int(focus_steal_count))
        quarantine_reason: str | None = None

        safe_ref, ref_violations = _validate_capture_ref(capture_ref)
        violations.extend(ref_violations)

        with self._lock:
            if is_baseline or seat_id not in self._baseline_focus:
                self._baseline_focus[seat_id] = identity
            else:
                baseline = self._baseline_focus[seat_id]
                if identity != baseline:
                    violations.append("DESKTOP1_FOCUS_DRIFT")
                    if steal_count == 0:
                        steal_count = 1
                    quarantine_reason = "Desktop-1 foreground window identity drift"

            if steal_count > 0:
                violations.append("DESKTOP1_FOCUS_STEAL")
                quarantine_reason = quarantine_reason or f"Desktop-1 focus steal count={steal_count}"

            summary = f"focus hwnd={hwnd} pid={pid} title={title_str}"
            return self._append_receipt_locked(
                seat_id=seat_id,
                session_id=session_id,
                event_kind="focus_sample",
                violations=violations,
                focus_steal_count=steal_count,
                payload_summary=summary,
                capture_ref=safe_ref,
                timestamp_utc=timestamp_utc,
                quarantine_reason=quarantine_reason,
            )

    def ingest_event(self, event: Mapping[str, Any]) -> PurityReceipt:
        """Ingest a generic JSON-like event mapping into the monitor."""
        seat_id = str(event.get("seat_id", "unknown-seat"))
        session_id = str(event.get("session_id", "unknown-session"))
        event_kind = str(event.get("event_kind", "action")).strip().lower()
        capture_ref = event.get("capture_ref")
        focus_steal_count = int(event.get("focus_steal_count", 0))
        timestamp_utc = event.get("timestamp_utc")
        ts_str = str(timestamp_utc) if timestamp_utc is not None else None

        if event_kind == "focus_sample":
            return self.record_focus_sample(
                seat_id,
                session_id,
                hwnd=event.get("hwnd"),
                pid=event.get("pid"),
                title=event.get("title"),
                focus_steal_count=focus_steal_count,
                is_baseline=bool(event.get("is_baseline", False)),
                capture_ref=str(capture_ref) if capture_ref is not None else None,
                timestamp_utc=ts_str,
            )
        return self.record_action(
            seat_id,
            session_id,
            str(event.get("action", "")),
            backend=str(event["backend"]) if event.get("backend") is not None else None,
            command=event.get("command"),
            payload=event.get("payload") if isinstance(event.get("payload"), Mapping) else None,
            capture_ref=str(capture_ref) if capture_ref is not None else None,
            focus_steal_count=focus_steal_count,
            timestamp_utc=ts_str,
        )

    def ingest_stream(self, events: Iterable[Mapping[str, Any]]) -> tuple[PurityReceipt, ...]:
        """Ingest an arbitrary iterable of event mappings."""
        return tuple(self.ingest_event(event) for event in events)

    def is_quarantined(self, seat_id: str) -> bool:
        with self._lock:
            return seat_id in self._quarantined

    def quarantine_records(self) -> tuple[QuarantineRecord, ...]:
        with self._lock:
            return tuple(self._quarantined.values())

    def receipts(self) -> tuple[PurityReceipt, ...]:
        with self._lock:
            return tuple(self._receipts)

    def snapshot(self) -> MonitorSnapshot:
        with self._lock:
            quarantined_seats = tuple(sorted(self._quarantined.keys()))
            ok = not quarantined_seats and self._total_violations == 0 and self._total_focus_steals == 0
            return MonitorSnapshot(
                ok=ok,
                exit_code=0 if ok else INPUT_PURITY_EXIT_CODE,
                total_receipts=len(self._receipts),
                seats_seen=tuple(sorted(self._seats_seen)),
                quarantined_seats=quarantined_seats,
                total_violations=self._total_violations,
                total_focus_steals=self._total_focus_steals,
                head_hash=self._prev_hash,
                verification_level=self._verification_level,
            )

    def export_receipts_jsonl(self, path: Path) -> Path:
        """Write all chained receipts to a JSONL file."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            lines = [json.dumps(r.to_dict(), sort_keys=True, separators=(",", ":")) for r in self._receipts]
        path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        return path


def _read_jsonl_objects(path: Path) -> list[dict[str, Any]]:
    raw = Path(path).read_text(encoding="utf-8").lstrip("\ufeff")
    items: list[dict[str, Any]] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parsed = json.loads(stripped)
        if isinstance(parsed, Mapping):
            items.append(dict(parsed))
    return items


def monitor_stream_file(
    path: Path,
    *,
    verification_level: str = "unit_verified",
) -> tuple[MonitorSnapshot, tuple[PurityReceipt, ...]]:
    """Stream events from a JSONL file through a fresh ``ContinuousPurityMonitor``."""
    monitor = ContinuousPurityMonitor(verification_level=verification_level)
    events = _read_jsonl_objects(path)
    receipts = monitor.ingest_stream(events)
    return monitor.snapshot(), receipts


def verify_chain_file(path: Path) -> ChainVerificationResult:
    """Load and cryptographically verify a JSONL receipt chain file."""
    entries = _read_jsonl_objects(path)
    return verify_chain(entries)
