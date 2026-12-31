"""Post-restart autonomous swarm revival, zero-drop urgent inbox, and SS-07 routing physics.

Implements Epic #4082-C / #4164:
- ``UrgentInboxStore``: durable atomic JSON/JSONL zero-drop urgent message queue
  with idempotency-key deduplication and explicit ack-on-delivery semantics.
- ``classify_recovery_action``: SS-07 standing routing physics (recover-before-redo,
  zero routine founder escalation).
- ``RestartReviver``: post-restart autonomous scanner and reviver for interrupted
  shifts and pending urgent inbox messages.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REQUIRED_HANDOFF_FIELDS: tuple[str, ...] = (
    "slot",
    "parent_cid",
    "child_cid",
    "branch",
    "status",
)


def quarantine_corrupt_json_file(
    path: str | Path,
    *,
    default_payload: Any | None = None,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Quarantine a corrupt or NUL-contaminated JSON file without touching worktrees.

    If ``default_payload`` is provided and the file was corrupted, atomically writes
    ``default_payload`` to the original path after moving the corrupt file to a
    ``.corrupt.<ts>.bak`` backup.
    """
    target = Path(path)
    if not target.exists():
        return {
            "corrupted": False,
            "path": str(target),
            "quarantined_path": None,
            "repaired": False,
            "reason": "missing",
        }

    raw = target.read_bytes()
    reason: str | None = None
    if b"\x00" in raw:
        reason = "nul_bytes"
    else:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            reason = "invalid_utf8"
        else:
            try:
                json.loads(text)
            except json.JSONDecodeError:
                reason = "invalid_json"

    if reason is None:
        return {
            "corrupted": False,
            "path": str(target),
            "quarantined_path": None,
            "repaired": False,
            "reason": "valid",
        }

    ts = time.time() if now_epoch is None else float(now_epoch)
    bak_path = target.with_name(f"{target.name}.corrupt.{int(ts)}.bak")
    os.replace(target, bak_path)

    repaired = False
    if default_payload is not None:
        _atomic_write_json(target, default_payload)
        repaired = True

    return {
        "corrupted": True,
        "path": str(target),
        "quarantined_path": str(bak_path),
        "repaired": repaired,
        "reason": reason,
    }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_json(path: Path, payload: Any) -> None:
    """Atomically persist JSON to ``path`` using tempfile + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _append_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(record), sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


@dataclass
class UrgentMessage:
    """Durable urgent inbox message with zero-drop retry metadata."""

    message_id: str
    recipient_cid: str
    message: str
    sender_cid: str = ""
    priority: str = "urgent"
    idempotency_key: str | None = None
    created_at: str = field(default_factory=_utc_now_iso)
    attempts: int = 0
    last_error: str | None = None
    acked_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> UrgentMessage:
        return cls(
            message_id=str(data["message_id"]),
            recipient_cid=str(data["recipient_cid"]),
            message=str(data["message"]),
            sender_cid=str(data.get("sender_cid", "")),
            priority=str(data.get("priority", "urgent")),
            idempotency_key=(
                str(data["idempotency_key"]) if data.get("idempotency_key") is not None else None
            ),
            created_at=str(data.get("created_at") or _utc_now_iso()),
            attempts=int(data.get("attempts", 0)),
            last_error=str(data["last_error"]) if data.get("last_error") is not None else None,
            acked_at=str(data["acked_at"]) if data.get("acked_at") is not None else None,
        )


@dataclass
class DeliveryReceipt:
    """Outcome of attempting to deliver pending urgent inbox messages."""

    attempted: int = 0
    delivered: int = 0
    failed: int = 0
    pending_remaining: int = 0
    delivered_ids: list[str] = field(default_factory=list)
    failed_ids: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _try_parse_urgent_message(item: Any) -> UrgentMessage | None:
    """Validate and parse a spool record; return ``None`` if schema-invalid."""
    if not isinstance(item, Mapping):
        return None
    for req_key in ("message_id", "recipient_cid", "message"):
        val = item.get(req_key)
        if not isinstance(val, str) or not val.strip():
            return None
    raw_attempts = item.get("attempts", 0)
    if isinstance(raw_attempts, bool):
        return None
    try:
        attempts = int(raw_attempts)
    except (TypeError, ValueError):
        return None
    if attempts < 0:
        return None
    try:
        return UrgentMessage.from_dict(item)
    except (KeyError, TypeError, ValueError):
        return None


class UrgentInboxStore:
    """Durable zero-drop urgent inbox persisted under ``<ops_dir>/urgent_inbox/``."""

    def __init__(self, ops_dir: str | Path) -> None:
        self.ops_dir = Path(ops_dir)
        self.inbox_dir = self.ops_dir / "urgent_inbox"
        self.pending_path = self.inbox_dir / "pending.json"
        self.acked_path = self.inbox_dir / "acked.jsonl"
        self.inbox_dir.mkdir(parents=True, exist_ok=True)

    def repair_if_corrupt(self, *, now_epoch: float | None = None) -> dict[str, Any]:
        """Quarantine a corrupt/NUL ``pending.json`` and reset it to ``[]``."""
        return quarantine_corrupt_json_file(
            self.pending_path,
            default_payload=[],
            now_epoch=now_epoch,
        )

    def _load_pending(self) -> list[UrgentMessage]:
        if not self.pending_path.exists():
            return []
        try:
            raw_bytes = self.pending_path.read_bytes()
        except OSError:
            return []
        if b"\x00" in raw_bytes:
            self.repair_if_corrupt()
            return []
        try:
            raw = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.repair_if_corrupt()
            return []
        if not isinstance(raw, list):
            return []
        messages: list[UrgentMessage] = []
        for item in raw:
            msg = _try_parse_urgent_message(item)
            if msg is not None:
                messages.append(msg)
        return messages

    def _save_pending(self, messages: list[UrgentMessage]) -> None:
        _atomic_write_json(self.pending_path, [m.to_dict() for m in messages])

    def _load_acked_by_idempotency(self) -> dict[str, UrgentMessage]:
        acked: dict[str, UrgentMessage] = {}
        if not self.acked_path.exists():
            return acked
        try:
            lines = self.acked_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return acked
        for line in lines:
            text = line.strip()
            if not text:
                continue
            try:
                item = json.loads(text)
            except (json.JSONDecodeError, ValueError):
                continue
            msg = _try_parse_urgent_message(item)
            if msg is not None and msg.idempotency_key:
                acked[msg.idempotency_key] = msg
        return acked

    def enqueue(
        self,
        recipient_cid: str,
        message: str,
        *,
        sender_cid: str = "",
        priority: str = "urgent",
        idempotency_key: str | None = None,
    ) -> UrgentMessage:
        """Durably enqueue an urgent message, deduplicating by ``idempotency_key``."""
        pending = self._load_pending()
        if idempotency_key is not None:
            for existing in pending:
                if existing.idempotency_key == idempotency_key:
                    return existing
            acked_map = self._load_acked_by_idempotency()
            if idempotency_key in acked_map:
                return acked_map[idempotency_key]

        msg = UrgentMessage(
            message_id=uuid.uuid4().hex,
            recipient_cid=str(recipient_cid),
            message=str(message),
            sender_cid=str(sender_cid),
            priority=str(priority),
            idempotency_key=idempotency_key,
        )
        pending.append(msg)
        self._save_pending(pending)
        return msg

    def drain_pending(self, recipient_cid: str | None = None) -> list[UrgentMessage]:
        """Return undelivered messages in FIFO order without dropping them."""
        pending = self._load_pending()
        if recipient_cid is None:
            return pending
        return [m for m in pending if m.recipient_cid == recipient_cid]

    def deliver_pending(
        self,
        deliver_fn: Callable[[UrgentMessage], Any],
        *,
        recipient_cid: str | None = None,
    ) -> DeliveryReceipt:
        """Deliver pending messages; ack ONLY on success, retain on failure."""
        pending = self._load_pending()
        remaining: list[UrgentMessage] = []
        receipt = DeliveryReceipt()

        for msg in pending:
            if recipient_cid is not None and msg.recipient_cid != recipient_cid:
                remaining.append(msg)
                continue

            receipt.attempted += 1
            try:
                result = deliver_fn(msg)
                succeeded = bool(result)
                error_text = None if succeeded else "deliver_fn returned falsy"
            except Exception as exc:  # noqa: BLE001 - isolate arbitrary deliver_fn errors
                succeeded = False
                error_text = f"{type(exc).__name__}: {exc}"

            if succeeded:
                msg.acked_at = _utc_now_iso()
                msg.last_error = None
                _append_jsonl(self.acked_path, msg.to_dict())
                receipt.delivered += 1
                receipt.delivered_ids.append(msg.message_id)
            else:
                msg.attempts += 1
                msg.last_error = error_text
                remaining.append(msg)
                receipt.failed += 1
                receipt.failed_ids.append(msg.message_id)
                if error_text:
                    receipt.errors[msg.message_id] = error_text

        self._save_pending(remaining)
        receipt.pending_remaining = len(remaining)
        return receipt


@dataclass
class RoutingDecision:
    """SS-07 recover-before-redo routing decision."""

    action: str
    reason: str
    recoverable_artifacts: list[str] = field(default_factory=list)
    requires_founder_escalation: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RevivalCandidate:
    """Shift/agent state snapshot discovered from ``.ops/shifts/*/card.json``."""

    cid: str = ""
    slot: str = ""
    branch: str = ""
    worktree_path: str = ""
    pr_number: int | None = None
    pr_state: str = ""
    worktree_exists: bool = False
    dirty_files: int = 0
    has_done_json: bool = False
    last_heartbeat_age_s: float | None = None
    in_flight_work: bool = False
    card_path: str = ""
    status: str = "active"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def classify_recovery_action(
    state: Mapping[str, Any] | RevivalCandidate,
    *,
    alive_heartbeat_threshold_s: float = 300.0,
) -> RoutingDecision:
    """Apply SS-07 recover-before-redo routing physics to a shift/agent state.

    Precedence:
    1. ``has_done_json`` or ``pr_state == "MERGED"`` -> ``retire_completed``
    2. ``pr_number`` present and ``pr_state == "OPEN"`` -> ``resume_existing_pr``
    3. ``worktree_exists`` and (``dirty_files > 0`` or ``in_flight_work``) -> ``recover_existing_worktree``
    4. ``cid`` alive/recent -> ``nudge_existing_conversation``
    5. Otherwise -> ``fresh_dispatch``
    """
    data: Mapping[str, Any] = state.to_dict() if isinstance(state, RevivalCandidate) else state

    cid = str(data.get("cid") or "").strip()
    branch = str(data.get("branch") or "").strip()
    pr_number = data.get("pr_number")
    pr_state = str(data.get("pr_state") or "").strip().upper()
    worktree_exists = bool(data.get("worktree_exists", False))
    dirty_files = int(data.get("dirty_files") or 0)
    has_done_json = bool(data.get("has_done_json", False))
    in_flight_work = bool(data.get("in_flight_work", False))
    raw_hb = data.get("last_heartbeat_age_s")
    last_heartbeat_age_s = float(raw_hb) if raw_hb is not None else None

    artifacts: list[str] = []
    if has_done_json:
        artifacts.append("DONE.json")
    if pr_number:
        artifacts.append(f"PR#{pr_number}")
    if worktree_exists:
        artifacts.append(f"worktree:{branch or 'existing'}")
    if cid:
        artifacts.append(f"cid:{cid}")

    if has_done_json or pr_state == "MERGED":
        reason = "DONE.json present" if has_done_json else f"PR #{pr_number} already MERGED"
        return RoutingDecision(
            action="retire_completed",
            reason=reason,
            recoverable_artifacts=artifacts,
            requires_founder_escalation=False,
        )

    if pr_number and pr_state == "OPEN":
        return RoutingDecision(
            action="resume_existing_pr",
            reason=f"Existing open PR #{pr_number}; resume instead of duplicating",
            recoverable_artifacts=artifacts,
            requires_founder_escalation=False,
        )

    if worktree_exists and (dirty_files > 0 or in_flight_work):
        return RoutingDecision(
            action="recover_existing_worktree",
            reason=(
                f"Existing worktree has {dirty_files} dirty file(s) / in-flight work; "
                "recover in-place"
            ),
            recoverable_artifacts=artifacts,
            requires_founder_escalation=False,
        )

    if cid and last_heartbeat_age_s is not None and last_heartbeat_age_s <= alive_heartbeat_threshold_s:
        return RoutingDecision(
            action="nudge_existing_conversation",
            reason=(
                f"Conversation {cid} heartbeat is fresh ({last_heartbeat_age_s:.1f}s <= "
                f"{alive_heartbeat_threshold_s:.1f}s)"
            ),
            recoverable_artifacts=artifacts,
            requires_founder_escalation=False,
        )

    return RoutingDecision(
        action="fresh_dispatch",
        reason="No prior completed artifact, open PR, dirty worktree, or live conversation",
        recoverable_artifacts=artifacts,
        requires_founder_escalation=False,
    )


@dataclass
class RevivalReceipt:
    """Structured receipt persisted after a post-restart autonomous revival sweep."""

    inbox_delivery: DeliveryReceipt
    scanned_shifts: int = 0
    decisions: dict[str, dict[str, Any]] = field(default_factory=dict)
    revived_slots: list[str] = field(default_factory=list)
    retired_slots: list[str] = field(default_factory=list)
    skipped_slots: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    dry_run: bool = False
    ledger_path: str = ""
    timestamp: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "inbox_delivery": self.inbox_delivery.to_dict(),
            "scanned_shifts": self.scanned_shifts,
            "decisions": dict(self.decisions),
            "revived_slots": list(self.revived_slots),
            "retired_slots": list(self.retired_slots),
            "skipped_slots": list(self.skipped_slots),
            "errors": list(self.errors),
            "dry_run": self.dry_run,
            "ledger_path": self.ledger_path,
            "timestamp": self.timestamp,
        }


@dataclass
class ShiftHandoffVerification:
    """Verification outcome for a shift rotation handoff and urgent inbox state."""

    valid: bool
    shift_dir: str
    json_present: bool
    md_present: bool
    missing_fields: list[str] = field(default_factory=list)
    parent_cid: str = ""
    child_cid: str = ""
    cid_binding_preserved: bool = False
    urgent_inbox_pending_count: int = 0
    urgent_inbox_zero_drop: bool = True
    corrupt_files_quarantined: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def verify_shift_handoff(
    shift_dir: str | Path,
    *,
    expected_parent_cid: str | None = None,
    expected_child_cid: str | None = None,
    inbox: UrgentInboxStore | None = None,
    repair_corrupt: bool = False,
    now_epoch: float | None = None,
) -> ShiftHandoffVerification:
    """Verify shift handoff artifacts, CID binding, and urgent inbox integrity."""
    sdir = Path(shift_dir)
    md_path = sdir / "SHIFT_HANDOFF.md"
    json_path = sdir / "SHIFT_HANDOFF.json"

    errors: list[str] = []
    missing_fields: list[str] = []
    corrupt_files_quarantined: list[str] = []
    parent_cid = ""
    child_cid = ""
    cid_binding_preserved = False
    urgent_inbox_pending_count = 0
    urgent_inbox_zero_drop = True

    md_present = False
    if md_path.exists():
        try:
            md_bytes = md_path.read_bytes()
        except OSError as exc:
            errors.append(f"SHIFT_HANDOFF.md read error: {exc}")
        else:
            if b"\x00" in md_bytes:
                errors.append("SHIFT_HANDOFF.md contains NUL bytes")
            else:
                try:
                    md_text = md_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    errors.append("SHIFT_HANDOFF.md is not valid UTF-8")
                else:
                    if md_text.strip():
                        md_present = True
                    else:
                        errors.append("SHIFT_HANDOFF.md is empty")
    else:
        errors.append("SHIFT_HANDOFF.md is missing")

    json_present = False
    payload: Mapping[str, Any] | None = None
    if json_path.exists():
        try:
            json_bytes = json_path.read_bytes()
        except OSError as exc:
            errors.append(f"SHIFT_HANDOFF.json read error: {exc}")
        else:
            corrupt_reason: str | None = None
            if b"\x00" in json_bytes:
                corrupt_reason = "SHIFT_HANDOFF.json contains NUL bytes"
            else:
                try:
                    decoded = json_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    corrupt_reason = "SHIFT_HANDOFF.json is not valid UTF-8"
                else:
                    try:
                        loaded = json.loads(decoded)
                    except json.JSONDecodeError:
                        corrupt_reason = "SHIFT_HANDOFF.json is invalid JSON"
                    else:
                        if not isinstance(loaded, Mapping):
                            corrupt_reason = "SHIFT_HANDOFF.json must be a JSON object"
                        else:
                            payload = loaded
                            json_present = True

            if corrupt_reason is not None:
                errors.append(corrupt_reason)
                if repair_corrupt and "must be a JSON object" not in corrupt_reason:
                    receipt = quarantine_corrupt_json_file(
                        json_path,
                        default_payload=None,
                        now_epoch=now_epoch,
                    )
                    if receipt.get("quarantined_path"):
                        corrupt_files_quarantined.append(str(receipt["quarantined_path"]))
    else:
        errors.append("SHIFT_HANDOFF.json is missing")

    if payload is not None:
        for req_field in REQUIRED_HANDOFF_FIELDS:
            val = payload.get(req_field)
            if not isinstance(val, str) or not val.strip():
                missing_fields.append(req_field)

        parent_cid = str(payload.get("parent_cid") or "").strip()
        child_cid = str(payload.get("child_cid") or "").strip()

        cid_ok = bool(parent_cid) and bool(child_cid)
        if expected_parent_cid is not None and parent_cid != expected_parent_cid:
            cid_ok = False
        if expected_child_cid is not None and child_cid != expected_child_cid:
            cid_ok = False
        cid_binding_preserved = cid_ok

    if inbox is not None:
        inbox_corrupt = False
        if inbox.pending_path.exists():
            try:
                raw_inbox = inbox.pending_path.read_bytes()
            except OSError as exc:
                errors.append(f"urgent inbox read error: {exc}")
                urgent_inbox_zero_drop = False
            else:
                if b"\x00" in raw_inbox:
                    inbox_corrupt = True
                else:
                    try:
                        parsed_inbox = json.loads(raw_inbox.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        inbox_corrupt = True
                    else:
                        if not isinstance(parsed_inbox, list):
                            inbox_corrupt = True

        if inbox_corrupt:
            urgent_inbox_zero_drop = False
            errors.append("urgent inbox pending.json is corrupted")
            if repair_corrupt:
                receipt = inbox.repair_if_corrupt(now_epoch=now_epoch)
                if receipt.get("quarantined_path"):
                    corrupt_files_quarantined.append(str(receipt["quarantined_path"]))
        else:
            pending_msgs = inbox.drain_pending()
            if parent_cid or child_cid:
                target_cids = {c for c in (parent_cid, child_cid) if c}
                urgent_inbox_pending_count = sum(
                    1 for m in pending_msgs if m.recipient_cid in target_cids
                )
            else:
                urgent_inbox_pending_count = len(pending_msgs)

    valid = (
        json_present
        and md_present
        and not missing_fields
        and cid_binding_preserved
        and urgent_inbox_zero_drop
        and not errors
    )
    return ShiftHandoffVerification(
        valid=valid,
        shift_dir=str(sdir),
        json_present=json_present,
        md_present=md_present,
        missing_fields=missing_fields,
        parent_cid=parent_cid,
        child_cid=child_cid,
        cid_binding_preserved=cid_binding_preserved,
        urgent_inbox_pending_count=urgent_inbox_pending_count,
        urgent_inbox_zero_drop=urgent_inbox_zero_drop,
        corrupt_files_quarantined=corrupt_files_quarantined,
        errors=errors,
    )


class RestartReviver:
    """Scan interrupted shifts, drain zero-drop urgent inbox, and revive autonomously."""

    def __init__(
        self,
        ops_dir: str | Path,
        *,
        alive_heartbeat_threshold_s: float = 300.0,
    ) -> None:
        self.ops_dir = Path(ops_dir)
        self.alive_heartbeat_threshold_s = float(alive_heartbeat_threshold_s)
        self.inbox = UrgentInboxStore(self.ops_dir)
        self.ledger_path = self.ops_dir / "revival_ledger.json"

    def scan_recoverable_shifts(
        self,
        shifts_dir: str | Path | None = None,
    ) -> list[RevivalCandidate]:
        """Scan ``<shifts_dir>/*/card.json`` for non-archived shifts."""
        root = Path(shifts_dir) if shifts_dir is not None else (self.ops_dir / "shifts")
        if not root.exists():
            return []

        candidates: list[RevivalCandidate] = []
        for card_path in sorted(root.glob("*/card.json")):
            try:
                card = json.loads(card_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(card, Mapping):
                continue

            status = str(card.get("status", "active")).strip().lower()
            if status in {"archived", "retired"}:
                continue

            shift_dir = card_path.parent
            has_done_json = (shift_dir / "DONE.json").exists() or bool(
                card.get("has_done_json", False)
            )
            handoff_data: Mapping[str, Any] = {}
            handoff_path = shift_dir / "SHIFT_HANDOFF.json"
            if handoff_path.exists():
                try:
                    loaded = json.loads(handoff_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, Mapping):
                        handoff_data = loaded
                except (OSError, json.JSONDecodeError):
                    pass

            wt_path_str = str(card.get("worktree_path") or handoff_data.get("worktree_path") or "")
            wt_exists = bool(card.get("worktree_exists", False)) or (
                bool(wt_path_str) and Path(wt_path_str).exists()
            )
            slot = str(card.get("slot") or shift_dir.name)
            pr_number_raw = card.get("pr_number", handoff_data.get("pr_number"))
            pr_number = int(pr_number_raw) if pr_number_raw is not None else None
            pr_state = str(card.get("pr_state") or handoff_data.get("pr_state") or "")
            dirty_files = int(card.get("dirty_files", handoff_data.get("dirty_files", 0)) or 0)
            in_flight_work = bool(
                card.get("in_flight_work", handoff_data.get("in_flight_work", False))
            )
            raw_hb = card.get("last_heartbeat_age_s")
            last_hb = float(raw_hb) if raw_hb is not None else None

            candidates.append(
                RevivalCandidate(
                    cid=str(card.get("cid") or ""),
                    slot=slot,
                    branch=str(card.get("branch") or handoff_data.get("branch") or ""),
                    worktree_path=wt_path_str,
                    pr_number=pr_number,
                    pr_state=pr_state,
                    worktree_exists=wt_exists,
                    dirty_files=dirty_files,
                    has_done_json=has_done_json,
                    last_heartbeat_age_s=last_hb,
                    in_flight_work=in_flight_work,
                    card_path=str(card_path),
                    status=status,
                )
            )
        return candidates

    def quarantine_corrupt_shift_files(
        self,
        shifts_dir: str | Path | None = None,
        *,
        now_epoch: float | None = None,
    ) -> list[dict[str, Any]]:
        """Scan ``*/card.json`` and ``*/SHIFT_HANDOFF.json`` and quarantine corrupt files."""
        root = Path(shifts_dir) if shifts_dir is not None else (self.ops_dir / "shifts")
        if not root.exists():
            return []

        quarantined: list[dict[str, Any]] = []
        for pattern in ("*/card.json", "*/SHIFT_HANDOFF.json"):
            for target in sorted(root.glob(pattern)):
                receipt = quarantine_corrupt_json_file(
                    target,
                    default_payload=None,
                    now_epoch=now_epoch,
                )
                if receipt.get("corrupted"):
                    quarantined.append(receipt)
        return quarantined

    def verify_shift_rotation(
        self,
        shift_dir: str | Path,
        *,
        expected_parent_cid: str | None = None,
        expected_child_cid: str | None = None,
        repair_corrupt: bool = False,
        now_epoch: float | None = None,
    ) -> ShiftHandoffVerification:
        """Verify a shift rotation handoff using this reviver's ``UrgentInboxStore``."""
        return verify_shift_handoff(
            shift_dir,
            expected_parent_cid=expected_parent_cid,
            expected_child_cid=expected_child_cid,
            inbox=self.inbox,
            repair_corrupt=repair_corrupt,
            now_epoch=now_epoch,
        )

    def revive(
        self,
        *,
        deliver_fn: Callable[[UrgentMessage], Any] | None = None,
        revive_fn: Callable[[RevivalCandidate, RoutingDecision], Any] | None = None,
        shifts_dir: str | Path | None = None,
        dry_run: bool = False,
    ) -> RevivalReceipt:
        """Drain urgent inbox, classify shifts via SS-07, and revive autonomously."""
        if not dry_run:
            self.inbox.repair_if_corrupt()
            self.quarantine_corrupt_shift_files(shifts_dir=shifts_dir)

        if dry_run or deliver_fn is None:
            pending = self.inbox.drain_pending()
            inbox_receipt = DeliveryReceipt(pending_remaining=len(pending))
        else:
            inbox_receipt = self.inbox.deliver_pending(deliver_fn)

        candidates = self.scan_recoverable_shifts(shifts_dir=shifts_dir)
        decisions: dict[str, dict[str, Any]] = {}
        revived_slots: list[str] = []
        retired_slots: list[str] = []
        skipped_slots: list[str] = []
        errors: list[str] = []

        for candidate in candidates:
            decision = classify_recovery_action(
                candidate,
                alive_heartbeat_threshold_s=self.alive_heartbeat_threshold_s,
            )
            decisions[candidate.slot] = decision.to_dict()

            if decision.action == "retire_completed":
                retired_slots.append(candidate.slot)
                continue

            if dry_run or revive_fn is None:
                skipped_slots.append(candidate.slot)
                continue

            try:
                revive_fn(candidate, decision)
                revived_slots.append(candidate.slot)
            except Exception as exc:  # noqa: BLE001 - isolate arbitrary revive_fn errors
                errors.append(f"revive failed for {candidate.slot}: {type(exc).__name__}: {exc}")

        receipt = RevivalReceipt(
            inbox_delivery=inbox_receipt,
            scanned_shifts=len(candidates),
            decisions=decisions,
            revived_slots=revived_slots,
            retired_slots=retired_slots,
            skipped_slots=skipped_slots,
            errors=errors,
            dry_run=dry_run,
            ledger_path=str(self.ledger_path),
        )
        if not dry_run:
            _atomic_write_json(self.ledger_path, receipt.to_dict())
        return receipt


__all__ = [
    "REQUIRED_HANDOFF_FIELDS",
    "DeliveryReceipt",
    "RestartReviver",
    "RevivalCandidate",
    "RevivalReceipt",
    "RoutingDecision",
    "ShiftHandoffVerification",
    "UrgentInboxStore",
    "UrgentMessage",
    "classify_recovery_action",
    "quarantine_corrupt_json_file",
    "verify_shift_handoff",
]
