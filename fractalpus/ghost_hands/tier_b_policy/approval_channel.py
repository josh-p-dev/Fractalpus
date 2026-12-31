# cli-only-intentional: reason=Migrated during W1-2 Ghost Hands package consolidation; unified in Wave 2 expiry=2027-06-30
"""Fail-closed approval channels and receipt schema for the Tier B policy engine."""

from __future__ import annotations

import json
import queue
import re
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

VALID_CHANNELS: frozenset[str] = frozenset({"tui", "voice", "timeout", "error", "policy"})
VALID_DECISIONS: frozenset[str] = frozenset({"approve", "reject", "take_control", "abort"})
HUMAN_DECISIONS: frozenset[str] = frozenset({"approve", "reject", "take_control"})

SCHEMA_VERSION_V1 = "tier_b_policy_receipt.v1"


class ApprovalChannelError(RuntimeError):
    """Raised when an approval channel fails or returns an invalid response."""


class AmbiguousVoiceCommandError(ApprovalChannelError):
    """Raised when a voice utterance is ambiguous, hedged, or unrecognized."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_receipt_id() -> str:
    return f"tbr-{uuid.uuid4().hex}"


@dataclass(frozen=True)
class TierBPolicyReceiptV1:
    """Immutable receipt emitted for every Tier B policy decision."""

    receipt_id: str
    request_id: str
    action_class: str
    matched_rules: tuple[str, ...]
    channel: str
    decision: str
    allowed: bool
    reason: str
    latency_ms: float
    timestamp_utc: str
    action_context: dict[str, Any]
    schema_version: str = SCHEMA_VERSION_V1

    def __post_init__(self) -> None:
        if self.channel not in VALID_CHANNELS:
            raise ValueError(f"Invalid channel {self.channel!r}; expected one of {sorted(VALID_CHANNELS)}")
        if self.decision not in VALID_DECISIONS:
            raise ValueError(f"Invalid decision {self.decision!r}; expected one of {sorted(VALID_DECISIONS)}")
        if self.decision != "approve" and self.allowed:
            raise ValueError(
                f"Fail-closed invariant violated: allowed must be False when decision is {self.decision!r}"
            )
        if not isinstance(self.matched_rules, tuple):
            object.__setattr__(self, "matched_rules", tuple(str(r) for r in self.matched_rules))

    def to_dict(self) -> dict[str, Any]:
        """Serialize this receipt into a JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "request_id": self.request_id,
            "action_class": self.action_class,
            "matched_rules": list(self.matched_rules),
            "channel": self.channel,
            "decision": self.decision,
            "allowed": self.allowed,
            "reason": self.reason,
            "latency_ms": float(self.latency_ms),
            "timestamp_utc": self.timestamp_utc,
            "action_context": dict(self.action_context),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TierBPolicyReceiptV1:
        """Deserialize a receipt from a mapping."""
        raw_rules = data.get("matched_rules", ())
        matched_rules = tuple(str(r) for r in raw_rules) if isinstance(raw_rules, (list, tuple)) else ()
        raw_context = data.get("action_context", {})
        action_context = dict(raw_context) if isinstance(raw_context, Mapping) else {}
        return cls(
            receipt_id=str(data["receipt_id"]),
            request_id=str(data["request_id"]),
            action_class=str(data["action_class"]),
            matched_rules=matched_rules,
            channel=str(data["channel"]),
            decision=str(data["decision"]),
            allowed=bool(data["allowed"]),
            reason=str(data.get("reason", "")),
            latency_ms=float(data.get("latency_ms", 0.0)),
            timestamp_utc=str(data.get("timestamp_utc", "")),
            action_context=action_context,
            schema_version=str(data.get("schema_version", SCHEMA_VERSION_V1)),
        )


@dataclass(frozen=True)
class ApprovalRequest:
    """Request presented to a human via a Tier B approval channel."""

    request_id: str
    action_class: str
    matched_rules: tuple[str, ...] = ()
    risk_level: str = "high"
    summary: str = ""
    action_context: dict[str, Any] = field(default_factory=dict)
    created_at_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "action_class": self.action_class,
            "matched_rules": list(self.matched_rules),
            "risk_level": self.risk_level,
            "summary": self.summary,
            "action_context": dict(self.action_context),
            "created_at_utc": self.created_at_utc or _utc_now_iso(),
        }


@dataclass(frozen=True)
class ApprovalDecision:
    """Normalized human decision returned by a TUI or voice adapter."""

    request_id: str
    decision: str
    channel: str
    raw_input: str = ""
    operator_note: str = ""


_APPROVE_PHRASES: frozenset[str] = frozenset({
    "approve",
    "yes approve",
    "approved",
    "confirm",
    "yes confirm",
    "go ahead approve",
    "allow action",
    "yes",
    "proceed",
    "go ahead",
})

_REJECT_PHRASES: frozenset[str] = frozenset({
    "reject",
    "deny",
    "denied",
    "stop",
    "cancel",
    "abort",
    "no",
    "do not proceed",
    "don't proceed",
    "block",
    "nope",
})

_TAKE_CONTROL_PHRASES: frozenset[str] = frozenset({
    "take control",
    "hand over",
    "handover",
    "manual control",
    "i'll take over",
    "i will take over",
    "pause give me control",
    "give me control",
    "let me handle",
    "take over",
})

_QUESTION_PREFIXES: tuple[str, ...] = (
    "should ",
    "could ",
    "would ",
    "can ",
    "do i ",
    "is it ",
)

_QUESTION_WORDS: frozenset[str] = frozenset({"should", "could", "would", "can"})

_HEDGE_PHRASES: tuple[str, ...] = (
    "not sure",
    "hold on",
)

_HEDGE_WORDS: frozenset[str] = frozenset({
    "maybe",
    "perhaps",
    "possibly",
    "might",
    "unsure",
    "uh",
    "um",
    "wait",
    "hmm",
    "either",
    "or",
})

_STRIP_PUNCT_RE = re.compile(r"[^\w\s']")
_COLLAPSE_WS_RE = re.compile(r"\s+")


def _contains_phrase(text: str, phrase: str) -> bool:
    return bool(re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text))


def normalize_voice_command(utterance: str) -> str | None:
    """Normalize a voice utterance to ``approve``, ``reject``, ``take_control``, or ``None``.

    Fail-closed: returns ``None`` for empty strings, questions, hedged/uncertain
    utterances, conflicting intent signals, or any unrecognized phrase.
    """
    if not isinstance(utterance, str):
        return None
    raw = utterance.strip()
    if not raw:
        return None
    if raw.endswith("?"):
        return None

    cleaned = _STRIP_PUNCT_RE.sub(" ", raw.lower())
    normalized = _COLLAPSE_WS_RE.sub(" ", cleaned).strip()
    if not normalized:
        return None

    if normalized in _QUESTION_WORDS or normalized.startswith(_QUESTION_PREFIXES):
        return None

    tokens = normalized.split(" ")
    if any(word in _HEDGE_WORDS for word in tokens):
        return None
    if any(_contains_phrase(normalized, phrase) for phrase in _HEDGE_PHRASES):
        return None

    # Exact unambiguous match first
    exact_matches: set[str] = set()
    if normalized in _APPROVE_PHRASES:
        exact_matches.add("approve")
    if normalized in _REJECT_PHRASES:
        exact_matches.add("reject")
    if normalized in _TAKE_CONTROL_PHRASES:
        exact_matches.add("take_control")

    if len(exact_matches) == 1:
        # Double-check there are no conflicting intent keywords inside the phrase
        return next(iter(exact_matches))
    if len(exact_matches) > 1:
        return None

    # Non-exact input: fail closed. Check if multiple intent buckets are referenced or unknown.
    return None


def _write_request_jsonl(request_path: str | Path, request: ApprovalRequest) -> None:
    path = Path(request_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(request.to_dict(), sort_keys=True) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()


_CONSUMED_LEDGER_LOCK = threading.Lock()
_CONSUMED_LEDGER_ENTRIES: dict[Path, set[tuple[int, str]]] = {}


def _read_matching_jsonl_entry(response_path: str | Path, request_id: str) -> Mapping[str, Any] | None:
    """Return the first unconsumed JSON object matching *request_id* and consume it atomically.

    ID-less entries and entries for other ``request_id`` values are never accepted.
    """
    path = Path(response_path)
    if not path.exists():
        return None
    resolved = path.resolve()
    with _CONSUMED_LEDGER_LOCK:
        consumed = _CONSUMED_LEDGER_ENTRIES.setdefault(resolved, set())
        content = path.read_text(encoding="utf-8")
        for idx, raw_line in enumerate(content.splitlines()):
            stripped = raw_line.strip()
            if not stripped or not stripped.startswith("{"):
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, Mapping):
                continue
            entry_req_id = parsed.get("request_id")
            if not isinstance(entry_req_id, str) or entry_req_id != request_id:
                continue
            key = (idx, entry_req_id)
            if key in consumed:
                continue
            consumed.add(key)
            return parsed
    return None


def _run_in_daemon_thread(fn: Callable[[], Any], timeout_s: float) -> Any:
    result_box: dict[str, Any] = {}
    error_box: dict[str, BaseException] = {}
    done = threading.Event()

    def _target() -> None:
        try:
            result_box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - surfaced to caller from daemon thread
            error_box["exc"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    if not done.wait(timeout=max(0.0, timeout_s)):
        raise TimeoutError("approval_timeout")
    if "exc" in error_box:
        raise error_box["exc"]
    return result_box.get("value")


def _parse_tui_payload(
    payload: Any, request_id: str, *, require_request_id: bool = False
) -> ApprovalDecision:
    raw_input = ""
    operator_note = ""
    decision_str = ""

    if isinstance(payload, Mapping):
        raw_input = json.dumps(dict(payload), sort_keys=True)
        if require_request_id and "request_id" not in payload:
            raise ApprovalChannelError("missing_request_id")
        if "request_id" in payload and (
            not isinstance(payload["request_id"], str) or payload["request_id"] != request_id
        ):
            raise ApprovalChannelError("request_id_mismatch")
        raw_decision = payload.get("decision")
        if not isinstance(raw_decision, str):
            raise ApprovalChannelError("invalid_decision_field")
        decision_str = raw_decision.strip().lower()
        note = payload.get("operator_note", "")
        operator_note = str(note) if note is not None else ""
    elif isinstance(payload, str):
        raw_input = payload
        stripped = payload.strip()
        if not stripped:
            raise ApprovalChannelError("empty_response")
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ApprovalChannelError("invalid_json") from exc
            if not isinstance(parsed, Mapping):
                raise ApprovalChannelError("invalid_json_object")
            return _parse_tui_payload(parsed, request_id, require_request_id=require_request_id)
        if require_request_id:
            raise ApprovalChannelError("missing_request_id")
        decision_str = stripped.lower()
    else:
        raise ApprovalChannelError("unsupported_response_type")

    if decision_str not in HUMAN_DECISIONS:
        raise ApprovalChannelError(f"unknown_decision:{decision_str}")

    return ApprovalDecision(
        request_id=request_id,
        decision=decision_str,
        channel="tui",
        raw_input=raw_input,
        operator_note=operator_note,
    )


def _extract_voice_text(
    payload: Any, request_id: str, *, require_request_id: bool = False
) -> str:
    if isinstance(payload, Mapping):
        if require_request_id and "request_id" not in payload:
            raise ApprovalChannelError("missing_request_id")
        if "request_id" in payload and (
            not isinstance(payload["request_id"], str) or payload["request_id"] != request_id
        ):
            raise ApprovalChannelError("request_id_mismatch")
        if "utterance" in payload and isinstance(payload["utterance"], str):
            return payload["utterance"]
        if "decision" in payload and isinstance(payload["decision"], str):
            return payload["decision"]
        raise ApprovalChannelError("missing_voice_utterance")
    if isinstance(payload, str):
        stripped = payload.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ApprovalChannelError("invalid_json") from exc
            if not isinstance(parsed, Mapping):
                raise ApprovalChannelError("invalid_json_object")
            return _extract_voice_text(parsed, request_id, require_request_id=require_request_id)
        if require_request_id:
            raise ApprovalChannelError("missing_request_id")
        return payload
    raise ApprovalChannelError("unsupported_response_type")


class TUIApprovalAdapter:
    """Approval adapter backed by a TUI queue, stdin stream, or JSONL file."""

    channel: str = "tui"

    def __init__(
        self,
        *,
        response_path: str | Path | None = None,
        request_path: str | Path | None = None,
        response_queue: queue.Queue[Any] | None = None,
        stdin_stream: TextIO | None = None,
        poll_interval_s: float = 0.01,
    ) -> None:
        self.response_path = Path(response_path) if response_path is not None else None
        self.request_path = Path(request_path) if request_path is not None else None
        self.response_queue = response_queue
        self.stdin_stream = stdin_stream
        self.poll_interval_s = max(0.001, float(poll_interval_s))

    def request_decision(self, request: ApprovalRequest, *, timeout_s: float = 2.0) -> ApprovalDecision:
        if self.request_path is not None:
            _write_request_jsonl(self.request_path, request)

        deadline = time.monotonic() + max(0.0, timeout_s)

        if self.response_queue is not None:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                payload = self.response_queue.get(timeout=remaining)
            except queue.Empty as exc:
                raise TimeoutError("approval_timeout") from exc
            return _parse_tui_payload(payload, request.request_id)

        if self.stdin_stream is not None:
            remaining = max(0.0, deadline - time.monotonic())

            def _read_line() -> str:
                line = self.stdin_stream.readline()  # type: ignore[union-attr]
                if line == "":
                    raise ApprovalChannelError("stdin_eof")
                return line

            raw = _run_in_daemon_thread(_read_line, remaining)
            return _parse_tui_payload(raw, request.request_id)

        if self.response_path is not None:
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError("approval_timeout")
                entry = _read_matching_jsonl_entry(self.response_path, request.request_id)
                if entry is not None:
                    if time.monotonic() > deadline:
                        raise TimeoutError("approval_timeout")
                    return _parse_tui_payload(entry, request.request_id, require_request_id=True)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("approval_timeout")
                time.sleep(min(self.poll_interval_s, remaining))

        raise ApprovalChannelError("no_tui_input_source")


class VoiceApprovalAdapter:
    """Approval adapter backed by a voice utterance, supplier, queue, or JSONL file."""

    channel: str = "voice"

    def __init__(
        self,
        *,
        utterance: str | None = None,
        utterance_supplier: Callable[[], str] | None = None,
        response_queue: queue.Queue[Any] | None = None,
        response_path: str | Path | None = None,
        request_path: str | Path | None = None,
        poll_interval_s: float = 0.01,
    ) -> None:
        self.utterance = utterance
        self.utterance_supplier = utterance_supplier
        self.response_queue = response_queue
        self.response_path = Path(response_path) if response_path is not None else None
        self.request_path = Path(request_path) if request_path is not None else None
        self.poll_interval_s = max(0.001, float(poll_interval_s))

    def request_decision(self, request: ApprovalRequest, *, timeout_s: float = 2.0) -> ApprovalDecision:
        if self.request_path is not None:
            _write_request_jsonl(self.request_path, request)

        deadline = time.monotonic() + max(0.0, timeout_s)
        payload: Any

        if self.utterance is not None:
            payload = self.utterance
        elif self.utterance_supplier is not None:
            remaining = max(0.0, deadline - time.monotonic())
            payload = _run_in_daemon_thread(self.utterance_supplier, remaining)
        elif self.response_queue is not None:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                payload = self.response_queue.get(timeout=remaining)
            except queue.Empty as exc:
                raise TimeoutError("approval_timeout") from exc
        elif self.response_path is not None:
            payload = None
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError("approval_timeout")
                entry = _read_matching_jsonl_entry(self.response_path, request.request_id)
                if entry is not None:
                    if time.monotonic() > deadline:
                        raise TimeoutError("approval_timeout")
                    payload = entry
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("approval_timeout")
                time.sleep(min(self.poll_interval_s, remaining))
        else:
            raise ApprovalChannelError("no_voice_input_source")

        raw_text = _extract_voice_text(
            payload, request.request_id, require_request_id=self.response_path is not None
        )
        normalized = normalize_voice_command(raw_text)
        if normalized is None:
            raise AmbiguousVoiceCommandError("ambiguous_voice_command")

        return ApprovalDecision(
            request_id=request.request_id,
            decision=normalized,
            channel="voice",
            raw_input=raw_text,
        )


class TierBApprovalBroker:
    """Fail-closed broker dispatching Tier B approval requests and emitting receipts."""

    def __init__(
        self,
        default_adapter: TUIApprovalAdapter | VoiceApprovalAdapter | None = None,
        *,
        audit_log: Any = None,
    ) -> None:
        self.default_adapter = default_adapter
        self.audit_log = audit_log
        self._consumed_lock = threading.Lock()
        self._consumed_request_ids: set[str] = set()

    def _build_receipt(
        self,
        request: ApprovalRequest,
        *,
        channel: str,
        decision: str,
        allowed: bool,
        reason: str,
        start_mono: float,
    ) -> TierBPolicyReceiptV1:
        latency_ms = max(0.0, (time.monotonic() - start_mono) * 1000.0)
        receipt = TierBPolicyReceiptV1(
            receipt_id=_new_receipt_id(),
            request_id=request.request_id,
            action_class=request.action_class,
            matched_rules=tuple(request.matched_rules),
            channel=channel,
            decision=decision,
            allowed=allowed,
            reason=reason,
            latency_ms=latency_ms,
            timestamp_utc=_utc_now_iso(),
            action_context=dict(request.action_context),
        )
        if self.audit_log is not None:
            self.audit_log.append(receipt)
        return receipt

    def request_approval(
        self,
        request: ApprovalRequest,
        *,
        timeout_s: float = 2.0,
        adapter: TUIApprovalAdapter | VoiceApprovalAdapter | None = None,
    ) -> TierBPolicyReceiptV1:
        """Request a human approval decision with strict fail-closed handling."""
        start_mono = time.monotonic()
        deadline_mono = start_mono + max(0.0, float(timeout_s))
        active_adapter = adapter if adapter is not None else self.default_adapter
        if active_adapter is None:
            return self._build_receipt(
                request,
                channel="error",
                decision="abort",
                allowed=False,
                reason="fail_closed_no_adapter",
                start_mono=start_mono,
            )

        with self._consumed_lock:
            if request.request_id in self._consumed_request_ids:
                return self._build_receipt(
                    request,
                    channel="error",
                    decision="abort",
                    allowed=False,
                    reason="fail_closed_replay_request_id",
                    start_mono=start_mono,
                )
            self._consumed_request_ids.add(request.request_id)

        try:
            decision = active_adapter.request_decision(request, timeout_s=timeout_s)
        except TimeoutError:
            return self._build_receipt(
                request,
                channel="timeout",
                decision="abort",
                allowed=False,
                reason="fail_closed_timeout",
                start_mono=start_mono,
            )
        except AmbiguousVoiceCommandError:
            return self._build_receipt(
                request,
                channel="voice",
                decision="abort",
                allowed=False,
                reason="fail_closed_ambiguous",
                start_mono=start_mono,
            )
        except (ApprovalChannelError, OSError, BrokenPipeError, EOFError, ValueError, Exception):  # noqa: BLE001 - fail-closed safety boundary
            return self._build_receipt(
                request,
                channel="error",
                decision="abort",
                allowed=False,
                reason="fail_closed_channel_error",
                start_mono=start_mono,
            )

        if time.monotonic() > deadline_mono:
            return self._build_receipt(
                request,
                channel="timeout",
                decision="abort",
                allowed=False,
                reason="fail_closed_timeout",
                start_mono=start_mono,
            )

        if (
            decision.channel not in ("tui", "voice")
            or decision.decision not in HUMAN_DECISIONS
            or decision.request_id != request.request_id
        ):
            return self._build_receipt(
                request,
                channel="error",
                decision="abort",
                allowed=False,
                reason="fail_closed_channel_error",
                start_mono=start_mono,
            )

        if request.action_class == "auth_mfa_captcha" and decision.channel not in ("tui", "voice"):
            return self._build_receipt(
                request,
                channel="error",
                decision="abort",
                allowed=False,
                reason="fail_closed_channel_error",
                start_mono=start_mono,
            )

        if decision.decision == "approve":
            return self._build_receipt(
                request,
                channel=decision.channel,
                decision="approve",
                allowed=True,
                reason="approved",
                start_mono=start_mono,
            )
        if decision.decision == "reject":
            return self._build_receipt(
                request,
                channel=decision.channel,
                decision="reject",
                allowed=False,
                reason="rejected",
                start_mono=start_mono,
            )
        return self._build_receipt(
            request,
            channel=decision.channel,
            decision="take_control",
            allowed=False,
            reason="take_control",
            start_mono=start_mono,
        )
