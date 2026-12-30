"""Zero-friction Tier-B approval prompts and Watchable PiP UX for Ghost Hands."""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar

from fractalpus.ghost_hands.handoff_queue import (
    HandoffQueue,
    is_approved_handoff_record,
    normalize_wall_reason,
)
from fractalpus.ghost_hands.standing_authority import BUCKET_A_IMMUTABLE_HARD_WALLS

T = TypeVar("T")

_DEFAULT_ACTIONS: tuple[dict[str, str], ...] = (
    {"id": "approve", "label": "Approve"},
    {"id": "reject", "label": "Reject"},
)

_DISALLOWED_APPROVAL_ACTORS: frozenset[str] = frozenset(
    {"", "bypass", "auto", "system", "system_timeout", "unknown"}
)

_WALL_METADATA: dict[str, dict[str, str]] = {
    "outbound_financial_spend": {
        "title": "Approve payment or spend?",
        "wall_label": "Payment / Spend",
        "explanation": "This action would send money, authorize a charge, or submit a billing commitment.",
        "recommended_action": "Review the amount and recipient in the active window, then Approve or Reject.",
    },
    "external_public_comms": {
        "title": "Approve external message or post?",
        "wall_label": "External Post / Message",
        "explanation": "This action would send a message, email, reply, or public post outside this workspace.",
        "recommended_action": "Check the audience and wording in the active window, then Approve or Reject.",
    },
    "destructive_irreversible_mutation": {
        "title": "Approve irreversible change?",
        "wall_label": "Irreversible Change",
        "explanation": "This action would permanently delete, overwrite, or destroy data or resources.",
        "recommended_action": "Confirm the target and backup status before choosing Approve or Reject.",
    },
    "captcha_or_turnstile": {
        "title": "Human check required",
        "wall_label": "Human Verification",
        "explanation": "The site presented a CAPTCHA or anti-bot challenge that only a human should complete.",
        "recommended_action": "Complete the check in the active window, then Approve to continue or Reject to stop.",
    },
    "missing_login_or_mfa": {
        "title": "Sign-in or MFA required",
        "wall_label": "Login / MFA",
        "explanation": "The active window needs your sign-in, password, or one-time verification code.",
        "recommended_action": "Sign in inside the active window, then Approve to continue or Reject to stop.",
    },
    "kyc_identity_verification": {
        "title": "Identity verification required",
        "wall_label": "Identity Check",
        "explanation": "The service is asking for personal identity documents or verification that requires you.",
        "recommended_action": "Complete identity verification directly if you trust this site, then Approve or Reject.",
    },
    "secret_keystore_or_private_key_access": {
        "title": "Approve sensitive key access?",
        "wall_label": "Secret / Private Key",
        "explanation": "This action requests access to a secret, keystore, credential file, or private key.",
        "recommended_action": "Only Approve if you explicitly expect this action to access the key; otherwise Reject.",
    },
}

_DATA_IMAGE_URI_RE = re.compile(r"data:image/[^\s\"']+", re.IGNORECASE)
_INTERNAL_ID_RE = re.compile(r"\b(?:hoff-[0-9a-f]+|rcpt-[0-9a-f]+|gh-[a-z0-9_-]+)\b", re.IGNORECASE)
_KV_NOISE_RE = re.compile(r"\b(?:lease_id|hdesk_name|tab_group_id)=\S+", re.IGNORECASE)
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_CREDENTIAL_RE = re.compile(
    r"(?:Bearer\s+\S+|\bsk-[A-Za-z0-9_-]{8,}|\bgh[pousr]_[A-Za-z0-9_]{8,}"
    r"|\b(?:password|passwd|pwd|token|secret|api_key)\s*[=:]\s*\S+)",
    re.IGNORECASE,
)
_BASE64_BLOB_RE = re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{40,}={0,2}(?![A-Za-z0-9+/=])")
_EMPTY_BRACKETS_RE = re.compile(r"(?:\(\s*\)|\[\s*\])")
_WHITESPACE_RE = re.compile(r"\s+")

_REMOTE_SCHEME_RE = re.compile(r"^(?:https?|ftp|file|data):", re.IGNORECASE)
_EMBEDDED_CREDS_RE = re.compile(r"://[^/\s@]+:[^/\s@]*@")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def sanitize_human_text(text: str | None) -> str:
    """Strip internal IDs, credentials, data URIs, and base64 soup from user-facing text."""
    if text is None:
        return ""
    cleaned = str(text)
    cleaned = _DATA_IMAGE_URI_RE.sub("", cleaned)
    cleaned = _CREDENTIAL_RE.sub("", cleaned)
    cleaned = _KV_NOISE_RE.sub("", cleaned)
    cleaned = _UUID_RE.sub("", cleaned)
    cleaned = _INTERNAL_ID_RE.sub("", cleaned)
    cleaned = _BASE64_BLOB_RE.sub("", cleaned)
    cleaned = _EMPTY_BRACKETS_RE.sub("", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    return cleaned


def validate_local_capture_ref(capture_ref: str | bytes | bytearray | memoryview | Path | None) -> str | None:
    """Validate that a capture reference is a safe local path under ``.ops/captures/``.

    Never reads file contents or embeds image bytes/base64 payloads.
    """
    if isinstance(capture_ref, (bytes, bytearray, memoryview)):
        raise ValueError("capture_ref must be a local file path under .ops/captures/, not raw bytes.")  # noqa: TRY004
    if capture_ref is None:
        return None

    raw = str(capture_ref).strip()
    if not raw:
        return None
    if "\x00" in raw:
        raise ValueError("capture_ref must not contain NUL bytes.")
    if _REMOTE_SCHEME_RE.match(raw):
        raise ValueError("capture_ref must be a local path under .ops/captures/, not a URI or URL.")
    if _EMBEDDED_CREDS_RE.search(raw):
        raise ValueError("capture_ref must not contain embedded credentials.")
    if raw.startswith(("\\\\", "//", "\\\\?\\", "\\\\.\\")):
        raise ValueError("capture_ref must not be a UNC or device path.")

    raw_parts = [part for part in re.split(r"[/\\]+", raw) if part != ""]
    if any(part == ".." for part in raw_parts):
        raise ValueError("capture_ref must not contain '..' path traversal segments.")

    for part in raw_parts:
        if _BASE64_BLOB_RE.search(part):
            raise ValueError("capture_ref must not contain raw base64-like blobs.")

    normalized = raw.replace("\\", "/")
    is_abs = normalized.startswith("/") or (len(raw_parts) > 0 and bool(_WINDOWS_DRIVE_RE.match(raw_parts[0])))

    if is_abs:
        search_parts = [part for part in raw_parts if part != "."]
    else:
        search_parts = [part for part in raw_parts if part != "."]
        if len(search_parts) < 3 or search_parts[0] != ".ops" or search_parts[1] != "captures":
            raise ValueError("capture_ref must be located under .ops/captures/.")

    found_idx: int | None = None
    for idx in range(len(search_parts) - 1):
        if search_parts[idx] == ".ops" and search_parts[idx + 1] == "captures":
            found_idx = idx
            break
    if found_idx is None or found_idx + 2 >= len(search_parts):
        raise ValueError("capture_ref must point to a file inside .ops/captures/.")

    if normalized.startswith("/"):
        return "/" + "/".join(search_parts)
    if is_abs and _WINDOWS_DRIVE_RE.match(search_parts[0]):
        return "/".join(search_parts)
    return "/".join(search_parts)


def _normalize_actions(
    actions: tuple[dict[str, str], ...] | list[dict[str, str]] | None,
) -> tuple[dict[str, str], ...]:
    if not actions:
        return tuple(dict(item) for item in _DEFAULT_ACTIONS)
    normalized: list[dict[str, str]] = []
    for item in actions:
        if isinstance(item, dict):
            action_id = sanitize_human_text(item.get("id", "")) or "action"
            label = sanitize_human_text(item.get("label", "")) or action_id.title()
            normalized.append({"id": action_id, "label": label})
    return tuple(normalized) if normalized else tuple(dict(item) for item in _DEFAULT_ACTIONS)


@dataclass(frozen=True)
class TierBApprovalPrompt:
    """Plain-English Tier-B approval prompt with Watchable PiP payload."""

    title: str
    wall_category: str
    wall_label: str
    wall_reason: str
    action_summary: str
    explanation: str
    recommended_action: str
    actions: tuple[dict[str, str], ...]
    capture_ref: str | None
    surface_label: str
    pip_status: dict[str, Any]
    created_utc: str

    def to_plain_text(self) -> str:
        """Render a crisp, sanitized multi-line prompt for humans."""
        action_labels = " / ".join(item.get("label", "") for item in self.actions if item.get("label"))
        lines = [
            sanitize_human_text(self.title),
            f"Check: {sanitize_human_text(self.wall_label)}",
            f"Window: {sanitize_human_text(self.surface_label)}",
            f"Action: {sanitize_human_text(self.action_summary)}",
            sanitize_human_text(self.explanation),
            f"Next: {sanitize_human_text(self.recommended_action)}",
            f"Options: {sanitize_human_text(action_labels or 'Approve / Reject')}",
        ]
        return "\n".join(line for line in lines if line)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation."""
        return {
            "title": self.title,
            "wall_category": self.wall_category,
            "wall_label": self.wall_label,
            "wall_reason": self.wall_reason,
            "action_summary": self.action_summary,
            "explanation": self.explanation,
            "recommended_action": self.recommended_action,
            "actions": [dict(item) for item in self.actions],
            "capture_ref": self.capture_ref,
            "surface_label": self.surface_label,
            "pip_status": dict(self.pip_status),
            "created_utc": self.created_utc,
        }


@dataclass(frozen=True)
class TierBApprovalReceipt:
    """Auditable outcome receipt for a Tier-B gated action."""

    approved: bool
    status: str
    decision: str
    wall_reason: str
    wall_category: str
    surface_id: str
    handoff_id: str
    actor: str
    pause_to_resume_ms: float
    confirm_to_resume_ms: float | None
    side_effects_executed: bool
    capture_ref: str | None
    prompt_summary: str
    pip_status: dict[str, Any]
    audit_receipt: dict[str, Any] | None
    timestamp_utc: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation."""
        return {
            "approved": self.approved,
            "status": self.status,
            "decision": self.decision,
            "wall_reason": self.wall_reason,
            "wall_category": self.wall_category,
            "surface_id": self.surface_id,
            "handoff_id": self.handoff_id,
            "actor": self.actor,
            "pause_to_resume_ms": self.pause_to_resume_ms,
            "confirm_to_resume_ms": self.confirm_to_resume_ms,
            "side_effects_executed": self.side_effects_executed,
            "capture_ref": self.capture_ref,
            "prompt_summary": self.prompt_summary,
            "pip_status": dict(self.pip_status),
            "audit_receipt": dict(self.audit_receipt) if isinstance(self.audit_receipt, dict) else None,
            "timestamp_utc": self.timestamp_utc,
            "reason": self.reason,
        }


def build_pip_status_payload(
    *,
    state: str,
    surface_label: str,
    wall_label: str,
    wall_category: str,
    headline: str,
    prompt_text: str,
    actions: tuple[dict[str, str], ...] | list[dict[str, str]] = (),
    capture_ref: str | None = None,
    pause_to_resume_ms: float | None = None,
) -> dict[str, Any]:
    """Build a focus-protected Watchable PiP status payload."""
    validated_ref = validate_local_capture_ref(capture_ref) if capture_ref is not None else None
    action_list = [
        {"id": sanitize_human_text(item.get("id", "")), "label": sanitize_human_text(item.get("label", ""))}
        for item in actions
        if isinstance(item, dict)
    ]
    return {
        "state": str(state).strip() or "idle",
        "focus_protected": True,
        "surface_label": sanitize_human_text(surface_label) or "Active window",
        "wall_label": sanitize_human_text(wall_label),
        "wall_category": str(wall_category).strip(),
        "headline": sanitize_human_text(headline),
        "prompt_text": sanitize_human_text(prompt_text),
        "actions": action_list,
        "capture_ref": validated_ref,
        "pause_to_resume_ms": round(float(pause_to_resume_ms), 3) if pause_to_resume_ms is not None else None,
        "timestamp_utc": _utc_now_iso(),
    }


def _wall_meta(canonical_reason: str) -> dict[str, str]:
    meta = _WALL_METADATA.get(canonical_reason)
    if meta is not None:
        return meta
    return {
        "title": "Human approval required",
        "wall_label": sanitize_human_text(canonical_reason.replace("_", " ").title()),
        "explanation": "This action requires explicit human confirmation before continuing.",
        "recommended_action": "Review the active window, then Approve or Reject.",
    }


def build_tier_b_prompt(
    wall_reason: str,
    *,
    action_summary: str,
    surface_label: str = "Active window",
    capture_ref: str | bytes | Path | None = None,
) -> TierBApprovalPrompt:
    """Build a sanitized, human-first :class:`TierBApprovalPrompt`."""
    canonical_reason, wall_category = normalize_wall_reason(wall_reason)
    if canonical_reason in BUCKET_A_IMMUTABLE_HARD_WALLS:
        wall_category = BUCKET_A_IMMUTABLE_HARD_WALLS[canonical_reason]

    validated_ref = validate_local_capture_ref(capture_ref)
    meta = _wall_meta(canonical_reason)
    clean_surface = sanitize_human_text(surface_label) or "Active window"
    clean_summary = sanitize_human_text(action_summary) or meta["title"]
    actions = _normalize_actions(_DEFAULT_ACTIONS)
    created_utc = _utc_now_iso()

    draft = TierBApprovalPrompt(
        title=meta["title"],
        wall_category=wall_category,
        wall_label=meta["wall_label"],
        wall_reason=canonical_reason,
        action_summary=clean_summary,
        explanation=meta["explanation"],
        recommended_action=meta["recommended_action"],
        actions=actions,
        capture_ref=validated_ref,
        surface_label=clean_surface,
        pip_status={},
        created_utc=created_utc,
    )
    pip_status = build_pip_status_payload(
        state="awaiting_approval",
        surface_label=clean_surface,
        wall_label=meta["wall_label"],
        wall_category=wall_category,
        headline=meta["title"],
        prompt_text=draft.to_plain_text(),
        actions=actions,
        capture_ref=validated_ref,
    )
    return replace(draft, pip_status=pip_status)


class TierBApprovalController:
    """Controller for fast `<2s` human Tier-B approvals over :class:`HandoffQueue`."""

    def __init__(
        self,
        handoff_queue: HandoffQueue | None = None,
        *,
        repo_root: Path | str = ".",
    ) -> None:
        self.handoff_queue = handoff_queue or HandoffQueue(repo_root=repo_root)
        self._lock = threading.Lock()
        self._paused_at: dict[str, float] = {}
        self._confirmed_at: dict[str, float] = {}

    def request_approval(
        self,
        surface_id: str,
        wall_reason: str,
        *,
        action_summary: str,
        surface_label: str | None = None,
        capture_ref: str | bytes | Path | None = None,
        notifier: Callable[..., Any] | None = None,
        on_prompt: Callable[[TierBApprovalPrompt, dict[str, Any]], Any] | None = None,
    ) -> tuple[dict[str, Any], TierBApprovalPrompt]:
        """Validate inputs, build a Tier-B prompt, and pause the target surface."""
        effective_label = surface_label if surface_label is not None else "Active window"
        prompt = build_tier_b_prompt(
            wall_reason,
            action_summary=action_summary,
            surface_label=effective_label,
            capture_ref=capture_ref,
        )
        handoff = self.handoff_queue.pause_surface(
            surface_id,
            prompt.wall_reason,
            step_narration=prompt.to_plain_text(),
            action_summary=prompt.action_summary,
            capture_ref=prompt.capture_ref or "",
            notifier=notifier,
        )
        handoff_id = str(handoff.get("handoff_id", ""))
        if handoff_id:
            with self._lock:
                self._paused_at[handoff_id] = time.perf_counter()
        if on_prompt is not None:
            on_prompt(prompt, handoff)
        return handoff, prompt

    def approve(
        self,
        handoff_id: str,
        *,
        actor: str = "human",
        note: str = "",
    ) -> dict[str, Any]:
        """Approve and resume a pending handoff from a valid human actor."""
        norm_actor = str(actor).strip().lower() if actor is not None else ""
        if norm_actor in _DISALLOWED_APPROVAL_ACTORS:
            raise ValueError(f"Disallowed approval actor {actor!r}; explicit human approval required.")
        with self._lock:
            self._confirmed_at[handoff_id] = time.perf_counter()
        return self.handoff_queue.resume_handoff(handoff_id, actor=actor, note=note)

    def reject(
        self,
        handoff_id: str,
        *,
        actor: str = "human",
        reason: str = "Rejected by human",
    ) -> dict[str, Any]:
        """Reject and abort a pending handoff."""
        with self._lock:
            self._confirmed_at[handoff_id] = time.perf_counter()
        return self.handoff_queue.abort_handoff(handoff_id, actor=actor, reason=reason)

    def await_decision(
        self,
        handoff_id: str,
        *,
        timeout_s: float = 30.0,
        poll_interval: float = 0.005,
        prompt: TierBApprovalPrompt | None = None,
    ) -> TierBApprovalReceipt:
        """Wait for a handoff decision with fail-closed timeout enforcement."""
        resolved = self.handoff_queue.wait_for_handoff(
            handoff_id,
            timeout=timeout_s,
            poll_interval=poll_interval,
            fail_closed_on_timeout=True,
        )
        done_at = time.perf_counter()
        with self._lock:
            paused_at = self._paused_at.pop(handoff_id, None)
            confirmed_at = self._confirmed_at.pop(handoff_id, None)

        pause_to_resume_ms = round((done_at - paused_at) * 1000.0, 3) if paused_at is not None else 0.0
        confirm_to_resume_ms = (
            round((done_at - confirmed_at) * 1000.0, 3) if confirmed_at is not None else None
        )

        if resolved is None:
            wall_reason = prompt.wall_reason if prompt is not None else ""
            wall_category = prompt.wall_category if prompt is not None else ""
            wall_label = prompt.wall_label if prompt is not None else ""
            surface_label = prompt.surface_label if prompt is not None else "Active window"
            capture_ref = prompt.capture_ref if prompt is not None else None
            prompt_summary = prompt.action_summary if prompt is not None else ""
            pip_status = build_pip_status_payload(
                state="aborted",
                surface_label=surface_label,
                wall_label=wall_label,
                wall_category=wall_category,
                headline="Timed out — action stopped",
                prompt_text="No human approval arrived in time. Nothing was executed.",
                actions=(),
                capture_ref=capture_ref,
                pause_to_resume_ms=pause_to_resume_ms,
            )
            return TierBApprovalReceipt(
                approved=False,
                status="aborted",
                decision="timeout_aborted",
                wall_reason=wall_reason,
                wall_category=wall_category,
                surface_id="",
                handoff_id=handoff_id,
                actor="system_timeout",
                pause_to_resume_ms=pause_to_resume_ms,
                confirm_to_resume_ms=confirm_to_resume_ms,
                side_effects_executed=False,
                capture_ref=capture_ref,
                prompt_summary=prompt_summary,
                pip_status=pip_status,
                audit_receipt=None,
                timestamp_utc=_utc_now_iso(),
                reason="timeout_fail_closed",
            )

        audit_raw = resolved.get("audit_receipt")
        audit_receipt: dict[str, Any] | None = dict(audit_raw) if isinstance(audit_raw, dict) else None
        approved = is_approved_handoff_record(resolved)
        actor = str(audit_receipt.get("actor", "")) if audit_receipt is not None else ""
        reason_detail = (
            str(audit_receipt.get("reason") or audit_receipt.get("note") or "")
            if audit_receipt is not None
            else ""
        )

        if approved:
            status = "resumed"
            decision = "approved"
            headline = "Approved — resuming"
            pip_text = "Human approval received."
        elif actor == "system_timeout" or reason_detail == "timeout_fail_closed":
            status = "aborted"
            decision = "timeout_aborted"
            headline = "Timed out — action stopped"
            pip_text = "No human approval arrived in time. Nothing was executed."
        else:
            status = "aborted"
            decision = "rejected"
            headline = "Rejected — action stopped"
            pip_text = "Action was rejected by human reviewer. Nothing was executed."

        wall_reason = str(resolved.get("wall_reason") or (prompt.wall_reason if prompt is not None else ""))
        wall_category = str(
            resolved.get("wall_category") or (prompt.wall_category if prompt is not None else "")
        )
        wall_label = prompt.wall_label if prompt is not None else _wall_meta(wall_reason)["wall_label"]
        surface_label = prompt.surface_label if prompt is not None else "Active window"
        surface_id = str(resolved.get("surface_id") or "")
        capture_ref = prompt.capture_ref if prompt is not None else validate_local_capture_ref(
            resolved.get("capture_ref")
        )
        prompt_summary = prompt.action_summary if prompt is not None else sanitize_human_text(
            resolved.get("action_summary", "")
        )

        pip_status = build_pip_status_payload(
            state=status,
            surface_label=surface_label,
            wall_label=wall_label,
            wall_category=wall_category,
            headline=headline,
            prompt_text=pip_text,
            actions=(),
            capture_ref=capture_ref,
            pause_to_resume_ms=pause_to_resume_ms,
        )
        return TierBApprovalReceipt(
            approved=approved,
            status=status,
            decision=decision,
            wall_reason=wall_reason,
            wall_category=wall_category,
            surface_id=surface_id,
            handoff_id=handoff_id,
            actor=actor,
            pause_to_resume_ms=pause_to_resume_ms,
            confirm_to_resume_ms=confirm_to_resume_ms,
            side_effects_executed=False,
            capture_ref=capture_ref,
            prompt_summary=prompt_summary,
            pip_status=pip_status,
            audit_receipt=audit_receipt,
            timestamp_utc=_utc_now_iso(),
            reason=reason_detail,
        )

    def run_gated_action(
        self,
        surface_id: str,
        wall_reason: str,
        action_fn: Callable[[], T],
        *,
        action_summary: str,
        surface_label: str | None = None,
        capture_ref: str | bytes | Path | None = None,
        timeout_s: float = 30.0,
        notifier: Callable[..., Any] | None = None,
        on_prompt: Callable[[TierBApprovalPrompt, dict[str, Any]], Any] | None = None,
        poll_interval: float = 0.005,
        bypass_requested: bool = False,
    ) -> tuple[TierBApprovalReceipt, T | None]:
        """Gate ``action_fn`` behind an explicit human Tier-B approval."""
        canonical_reason, wall_category = normalize_wall_reason(wall_reason)
        if canonical_reason in BUCKET_A_IMMUTABLE_HARD_WALLS:
            wall_category = BUCKET_A_IMMUTABLE_HARD_WALLS[canonical_reason]
        validated_ref = validate_local_capture_ref(capture_ref)

        if bypass_requested:
            meta = _wall_meta(canonical_reason)
            clean_label = sanitize_human_text(surface_label) if surface_label is not None else "Active window"
            clean_summary = sanitize_human_text(action_summary) or meta["title"]
            pip_status = build_pip_status_payload(
                state="aborted",
                surface_label=clean_label or "Active window",
                wall_label=meta["wall_label"],
                wall_category=wall_category,
                headline="Blocked — bypass not allowed",
                prompt_text="Tier-B approval walls cannot be bypassed. Nothing was executed.",
                actions=(),
                capture_ref=validated_ref,
                pause_to_resume_ms=0.0,
            )
            blocked_receipt = TierBApprovalReceipt(
                approved=False,
                status="aborted",
                decision="policy_blocked",
                wall_reason=canonical_reason,
                wall_category=wall_category,
                surface_id=str(surface_id).strip(),
                handoff_id="",
                actor="bypass",
                pause_to_resume_ms=0.0,
                confirm_to_resume_ms=None,
                side_effects_executed=False,
                capture_ref=validated_ref,
                prompt_summary=clean_summary,
                pip_status=pip_status,
                audit_receipt=None,
                timestamp_utc=_utc_now_iso(),
                reason="bypass_blocked_fail_closed",
            )
            return blocked_receipt, None

        handoff, prompt = self.request_approval(
            surface_id,
            canonical_reason,
            action_summary=action_summary,
            surface_label=surface_label,
            capture_ref=validated_ref,
            notifier=notifier,
            on_prompt=on_prompt,
        )
        handoff_id = str(handoff.get("handoff_id", ""))
        receipt = self.await_decision(
            handoff_id,
            timeout_s=timeout_s,
            poll_interval=poll_interval,
            prompt=prompt,
        )
        persisted = self.handoff_queue.get_handoff(handoff_id)
        approved = (
            receipt.approved
            and receipt.status == "resumed"
            and is_approved_handoff_record(persisted)
        )
        if not approved:
            return receipt, None

        result = action_fn()
        return replace(receipt, side_effects_executed=True), result
