"""Per-surface Tier-B human handoff queue with atomic JSON persistence."""

from __future__ import annotations

import contextlib
import copy
import json
import os
import re
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.standing_authority import (
    BUCKET_A_IMMUTABLE_HARD_WALLS,
    IMMUTABLE_HARD_WALLS,
)

VALID_HANDOFF_STATUSES: frozenset[str] = frozenset({"pending", "resumed", "aborted"})
VALID_LIST_STATUSES: frozenset[str] = VALID_HANDOFF_STATUSES | frozenset({"all"})

WALL_REASON_ALIASES: dict[str, str] = {
    # Auth / login / MFA
    "login": "missing_login_or_mfa",
    "mfa": "missing_login_or_mfa",
    "auth": "missing_login_or_mfa",
    "2fa": "missing_login_or_mfa",
    "otp": "missing_login_or_mfa",
    "sso": "missing_login_or_mfa",
    "login_or_mfa": "missing_login_or_mfa",
    # CAPTCHA / anti-bot
    "captcha": "captcha_or_turnstile",
    "turnstile": "captcha_or_turnstile",
    "recaptcha": "captcha_or_turnstile",
    "hcaptcha": "captcha_or_turnstile",
    "anti_bot": "captcha_or_turnstile",
    # Financial / billing / spend
    "payment": "outbound_financial_spend",
    "payments": "outbound_financial_spend",
    "spend": "outbound_financial_spend",
    "billing": "outbound_financial_spend",
    "checkout": "outbound_financial_spend",
    "financial_spend": "outbound_financial_spend",
    # External / public comms
    "external_post": "external_public_comms",
    "public_post": "external_public_comms",
    "external_comms": "external_public_comms",
    "send_email": "external_public_comms",
    "social_post": "external_public_comms",
    # Destructive / irreversible mutation
    "destructive": "destructive_irreversible_mutation",
    "destructive_mutation": "destructive_irreversible_mutation",
    "irreversible_delete": "destructive_irreversible_mutation",
    "delete_prod": "destructive_irreversible_mutation",
    # KYC / identity verification
    "kyc": "kyc_identity_verification",
    "identity_verification": "kyc_identity_verification",
    # Secrets / keystore / credentials
    "secret": "secret_keystore_or_private_key_access",
    "keystore": "secret_keystore_or_private_key_access",
    "private_key": "secret_keystore_or_private_key_access",
    "credentials": "secret_keystore_or_private_key_access",
}

_NORMALIZE_SEP_RE = re.compile(r"[\s\-]+")

_DISALLOWED_APPROVAL_ACTORS: frozenset[str] = frozenset(
    {"", "bypass", "auto", "system", "system_timeout", "unknown"}
)

_CACHE_MTIME_SAFETY_NS = 100_000_000
_REPLACE_MAX_ATTEMPTS = 10
_REPLACE_RETRY_SLEEP_S = 0.005


def is_approved_handoff_record(record: dict[str, Any] | None) -> bool:
    """Return ``True`` only for handoff records resumed with a valid human/non-bypass actor."""
    if not isinstance(record, dict):
        return False
    if record.get("status") != "resumed":
        return False
    receipt = record.get("audit_receipt")
    if not isinstance(receipt, dict):
        return False
    if receipt.get("action") != "resume":
        return False
    actor = str(receipt.get("actor") or "").strip().lower()
    return actor not in _DISALLOWED_APPROVAL_ACTORS


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_wall_reason(reason: str) -> tuple[str, str]:
    """Normalize a wall reason or alias into ``(canonical_wall_reason, wall_category)``.

    Accepts all canonical immutable hard-wall keys as well as entries in
    :data:`WALL_REASON_ALIASES` (case-insensitive, with ``-`` and whitespace
    normalized to ``_``). Raises :class:`ValueError` for empty or unknown
    reasons.
    """
    raw = reason if isinstance(reason, str) else ""
    cleaned = _NORMALIZE_SEP_RE.sub("_", raw.strip().lower()).strip("_")
    if not cleaned:
        raise ValueError("wall_reason must not be empty.")

    if cleaned in IMMUTABLE_HARD_WALLS:
        canonical = cleaned
    elif cleaned in WALL_REASON_ALIASES:
        canonical = WALL_REASON_ALIASES[cleaned]
    else:
        valid_keys = ", ".join(sorted(IMMUTABLE_HARD_WALLS))
        raise ValueError(
            f"Unknown wall_reason {reason!r}. Expected one of: {valid_keys} (or a supported alias)."
        )

    return canonical, BUCKET_A_IMMUTABLE_HARD_WALLS[canonical]


class HandoffQueue:
    """Thread-safe, disk-backed per-surface Tier-B human handoff queue.

    Each paused surface gets its own :class:`threading.Event` gate (cleared
    while paused, set when unblocked), so pausing one surface never blocks or
    stalls sibling surfaces. All read, update, and wait operations reload from
    disk so external CLI commands (for example ``fractalpus hands resume <id>``)
    unblock an in-process waiting thread.
    """

    def __init__(
        self,
        store_path: Path | str | None = None,
        *,
        repo_root: Path | str = ".",
    ) -> None:
        if store_path is None:
            self._store_path = Path(repo_root) / ".ops" / "ghost_hands_handoffs.json"
        else:
            self._store_path = Path(store_path)
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._events: dict[str, threading.Event] = {}
        self._cache_stat: tuple[int, int] | None = None
        self._cache_records: list[dict[str, Any]] | None = None

    @property
    def store_path(self) -> Path:
        """Return the JSON backing store path."""
        return self._store_path

    def _get_or_create_event_locked(self, surface_id: str) -> threading.Event:
        event = self._events.get(surface_id)
        if event is None:
            event = threading.Event()
            event.set()
            self._events[surface_id] = event
        return event

    def _load_records_locked(self) -> list[dict[str, Any]]:
        if not self._store_path.is_file():
            self._cache_stat = None
            self._cache_records = None
            self._sync_events_locked([])
            return []
        try:
            st = self._store_path.stat()
            stat_key = (st.st_mtime_ns, st.st_size)
            if (
                self._cache_records is not None
                and self._cache_stat == stat_key
                and abs(time.time_ns() - st.st_mtime_ns) >= _CACHE_MTIME_SAFETY_NS
            ):
                records = copy.deepcopy(self._cache_records)
                self._sync_events_locked(records)
                return records

            raw = self._store_path.read_text(encoding="utf-8")
            if not raw.strip():
                self._cache_stat = stat_key
                self._cache_records = []
                self._sync_events_locked([])
                return []
            parsed = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._cache_stat = None
            self._cache_records = None
            self._sync_events_locked([])
            return []

        if isinstance(parsed, list):
            records = [item for item in parsed if isinstance(item, dict)]
        elif isinstance(parsed, dict) and isinstance(parsed.get("handoffs"), list):
            records = [item for item in parsed["handoffs"] if isinstance(item, dict)]
        else:
            records = []

        self._cache_records = copy.deepcopy(records)
        self._cache_stat = stat_key
        self._sync_events_locked(records)
        return records

    def _save_records_locked(self, records: list[dict[str, Any]]) -> None:
        self._store_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "updated_utc": _utc_now_iso(),
            "handoffs": records,
        }
        encoded = json.dumps(payload, indent=2) + "\n"
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self._store_path.parent,
                prefix=f".{self._store_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(encoded)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            for attempt in range(_REPLACE_MAX_ATTEMPTS):
                try:
                    os.replace(tmp_path, self._store_path)
                    break
                except PermissionError:
                    if attempt + 1 >= _REPLACE_MAX_ATTEMPTS:
                        raise
                    time.sleep(_REPLACE_RETRY_SLEEP_S)
        except Exception:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
            raise

        self._cache_records = copy.deepcopy(records)
        try:
            st = self._store_path.stat()
            self._cache_stat = (st.st_mtime_ns, st.st_size)
        except OSError:
            self._cache_stat = None
        self._sync_events_locked(records, notify=True)

    def _sync_events_locked(
        self,
        records: list[dict[str, Any]],
        *,
        notify: bool = False,
    ) -> None:
        paused_surfaces = {
            str(record["surface_id"])
            for record in records
            if record.get("status") == "pending" and record.get("surface_id")
        }
        changed = False
        for surface_id in paused_surfaces:
            event = self._get_or_create_event_locked(surface_id)
            if event.is_set():
                event.clear()
                changed = True
        for surface_id, event in list(self._events.items()):
            if surface_id not in paused_surfaces and not event.is_set():
                event.set()
                changed = True
        if changed or notify:
            self._condition.notify_all()

    def pause_surface(
        self,
        surface_id: str,
        wall_reason: str,
        *,
        step_narration: str = "",
        notes: str = "",
        action_summary: str = "",
        capture_ref: str = "",
        notifier: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """Pause a single surface on an immutable Tier-B wall and record the handoff."""
        sid = str(surface_id).strip() if surface_id is not None else ""
        if not sid:
            raise ValueError("surface_id must not be empty.")
        canonical_reason, wall_category = normalize_wall_reason(wall_reason)

        record: dict[str, Any] = {
            "handoff_id": f"hoff-{uuid.uuid4().hex[:12]}",
            "surface_id": sid,
            "wall_reason": canonical_reason,
            "wall_category": wall_category,
            "created_utc": _utc_now_iso(),
            "status": "pending",
            "scope_isolated": True,
            "step_narration": str(step_narration),
            "notes": str(notes),
            "audit_receipt": None,
        }
        if str(action_summary):
            record["action_summary"] = str(action_summary)
        if str(capture_ref):
            record["capture_ref"] = str(capture_ref)

        with self._lock:
            records = self._load_records_locked()
            records.append(record)
            self._save_records_locked(records)

        if notifier is not None:
            with contextlib.suppress(Exception):
                notifier(
                    surface_id=sid,
                    handoff_id=record["handoff_id"],
                    wall_reason=canonical_reason,
                    step_narration=record["step_narration"],
                )

        return copy.deepcopy(record)

    def list_handoffs(self, status: str = "all") -> list[dict[str, Any]]:
        """Reload from disk and return handoff records filtered by ``status``."""
        norm_status = str(status).strip().lower()
        if norm_status not in VALID_LIST_STATUSES:
            valid_list = ", ".join(sorted(VALID_LIST_STATUSES))
            raise ValueError(f"Invalid status filter {status!r}. Expected one of: {valid_list}.")

        with self._lock:
            records = self._load_records_locked()
            if norm_status == "all":
                return copy.deepcopy(records)
            return copy.deepcopy(
                [record for record in records if record.get("status") == norm_status]
            )

    def get_handoff(self, handoff_id: str) -> dict[str, Any] | None:
        """Reload from disk and return the matching handoff record, or ``None``."""
        with self._lock:
            records = self._load_records_locked()
            for record in records:
                if record.get("handoff_id") == handoff_id:
                    return copy.deepcopy(record)
            return None

    def resume_handoff(
        self,
        handoff_id: str,
        *,
        actor: str = "human",
        note: str = "",
    ) -> dict[str, Any]:
        """Mark a pending handoff as ``resumed`` with an audit receipt."""
        return self._resolve_handoff(
            handoff_id,
            new_status="resumed",
            action="resume",
            actor=actor,
            detail_key="note",
            detail_value=note,
        )

    def abort_handoff(
        self,
        handoff_id: str,
        *,
        actor: str = "human",
        reason: str = "",
    ) -> dict[str, Any]:
        """Mark a pending handoff as ``aborted`` with an audit receipt."""
        return self._resolve_handoff(
            handoff_id,
            new_status="aborted",
            action="abort",
            actor=actor,
            detail_key="reason",
            detail_value=reason,
        )

    def _resolve_handoff(
        self,
        handoff_id: str,
        *,
        new_status: str,
        action: str,
        actor: str,
        detail_key: str,
        detail_value: str,
    ) -> dict[str, Any]:
        with self._lock:
            records = self._load_records_locked()
            target: dict[str, Any] | None = None
            for record in records:
                if record.get("handoff_id") == handoff_id:
                    target = record
                    break
            if target is None:
                raise KeyError(f"Unknown handoff_id: {handoff_id!r}")
            current_status = target.get("status")
            if current_status != "pending":
                raise ValueError(
                    f"Handoff {handoff_id!r} cannot be resolved from status {current_status!r}."
                )

            target["status"] = new_status
            target["audit_receipt"] = {
                "receipt_id": f"rcpt-{uuid.uuid4().hex[:12]}",
                "action": action,
                "actor": str(actor),
                "timestamp_utc": _utc_now_iso(),
                detail_key: str(detail_value),
            }
            self._save_records_locked(records)
            return copy.deepcopy(target)

    def is_surface_paused(self, surface_id: str) -> bool:
        """Reload from disk and return ``True`` if ``surface_id`` has any pending handoff."""
        with self._lock:
            records = self._load_records_locked()
            return any(
                record.get("surface_id") == surface_id and record.get("status") == "pending"
                for record in records
            )

    def wait_for_surface(
        self,
        surface_id: str,
        timeout: float | None = None,
        *,
        poll_interval: float = 0.005,
    ) -> bool:
        """Block until ``surface_id`` has no pending handoffs, or ``timeout`` expires.

        Uses :attr:`_condition` for immediate in-process wakeups while
        periodically reloading from disk at ``poll_interval`` so external CLI
        resolutions also unblock this thread promptly.

        Returns ``True`` if the surface is unblocked, or ``False`` on timeout.
        """
        eff_poll = max(0.001, float(poll_interval))
        deadline = None if timeout is None else time.monotonic() + float(timeout)

        with self._condition:
            while True:
                records = self._load_records_locked()
                paused = any(
                    record.get("surface_id") == surface_id and record.get("status") == "pending"
                    for record in records
                )
                if not paused:
                    return True

                if deadline is None:
                    self._condition.wait(timeout=eff_poll)
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._condition.wait(timeout=min(eff_poll, remaining))

    def wait_for_handoff(
        self,
        handoff_id: str,
        timeout: float | None = None,
        *,
        poll_interval: float = 0.005,
        fail_closed_on_timeout: bool = False,
    ) -> dict[str, Any] | None:
        """Block until ``handoff_id`` leaves ``pending`` status, or ``timeout`` expires.

        Returns a deep copy of the terminal record (``"resumed"`` or
        ``"aborted"``). If the record does not exist, returns ``None``
        immediately. On timeout, if ``fail_closed_on_timeout`` is ``True``,
        attempts to atomically abort the handoff as ``system_timeout`` and
        returns the resulting record (or the concurrently resolved record if a
        resolution raced with the timeout). Otherwise returns ``None``.
        """
        eff_poll = max(0.001, float(poll_interval))
        deadline = None if timeout is None else time.monotonic() + float(timeout)

        with self._condition:
            while True:
                records = self._load_records_locked()
                target: dict[str, Any] | None = None
                for record in records:
                    if record.get("handoff_id") == handoff_id:
                        target = record
                        break
                if target is None:
                    return None
                if target.get("status") != "pending":
                    return copy.deepcopy(target)

                if deadline is None:
                    self._condition.wait(timeout=eff_poll)
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._condition.wait(timeout=min(eff_poll, remaining))

        if not fail_closed_on_timeout:
            return None
        try:
            return self.abort_handoff(
                handoff_id,
                actor="system_timeout",
                reason="timeout_fail_closed",
            )
        except KeyError:
            return None
        except ValueError:
            return self.get_handoff(handoff_id)
