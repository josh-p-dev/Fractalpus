"""Canonical Comms v2 envelope schema, priority defaults, and secret redaction.

Pure Python 3.10+ stdlib only, LF line endings, zero import-time side effects.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import math
import re
import threading
from typing import Any
import uuid

try:
    from hooks._hook_envelope import redact_secret_text as _hook_redact_secret_text
except ImportError:
    _hook_redact_secret_text = None  # type: ignore[assignment]

__all__ = [
    "EnvelopeKind",
    "EnvelopePriority",
    "DEFAULT_PRIORITY_BY_KIND",
    "redact_secret_text",
    "redact_payload",
    "CommsEnvelopeV1",
    "make_envelope",
]

_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----)?",
)
_GITHUB_TOKEN_RE = re.compile(
    r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
)
_API_KEY_RE = re.compile(
    r"\bsk-(?:ant|proj)-[A-Za-z0-9_-]{12,}\b|\bsk-[A-Za-z0-9_-]{20,}\b|\bAIza[0-9A-Za-z_-]{20,}\b"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_KV_SECRET_RE = re.compile(
    r"(?i)\b((?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|private[_-]?key)"
    r"\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_SECRET_KEY_RE = re.compile(
    r"(?i)(?:secret|token|password|passwd|pwd|api[_-]?key|private[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret)"
)
_NUMERIC_TOKEN_TELEMETRY_KEY_RE = re.compile(
    r"(?i)^(?:llm_tokens_used|[a-z0-9_]*_tokens_used|[a-z0-9_]*_token_count|[a-z0-9_]*_tokens)$"
)
_NON_TOKEN_SECRET_KEY_RE = re.compile(
    r"(?i)(?:secret|password|passwd|pwd|api[_-]?key|private[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret)"
)


def _fallback_redact_secret_text(text: str, max_len: int = 240) -> str:
    """Pure-stdlib fallback secret redactor when `hooks._hook_envelope` is unavailable."""
    if isinstance(max_len, bool) or not isinstance(max_len, int) or max_len < 0:
        raise ValueError(f"max_len must be a non-negative int, got {max_len!r}")
    if text is None:
        cleaned = ""
    elif isinstance(text, str):
        cleaned = text
    else:
        cleaned = str(text)

    if cleaned:
        cleaned = _PRIVATE_KEY_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", cleaned)
        cleaned = _GITHUB_TOKEN_RE.sub("[REDACTED_TOKEN]", cleaned)
        cleaned = _API_KEY_RE.sub("[REDACTED_API_KEY]", cleaned)
        cleaned = _BEARER_RE.sub(r"\1[REDACTED]", cleaned)
        cleaned = _KV_SECRET_RE.sub(r"\1[REDACTED]", cleaned)

    if max_len > 0 and len(cleaned) > max_len:
        if max_len > 3:
            return cleaned[: max_len - 3] + "..."
        return cleaned[:max_len]
    return cleaned


def redact_secret_text(text: str, max_len: int = 240) -> str:
    """Redact common secret patterns from `text` and truncate to `max_len`."""
    if _hook_redact_secret_text is not None:
        return _hook_redact_secret_text(text, max_len=max_len)
    return _fallback_redact_secret_text(text, max_len=max_len)


_TELEMETRY_GUARD = threading.local()


def _emit_comms_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if getattr(_TELEMETRY_GUARD, "active", False):
        return None
    _TELEMETRY_GUARD.active = True
    try:
        try:
            from fractalpus.octopus_ledger.emitter import record_organ_activation
        except Exception:
            return None
        organ_id = "fractalpus.comms.envelope"
        eff_ops = None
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
                phase=f"comms:{action}",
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
    finally:
        _TELEMETRY_GUARD.active = False


def _redact_payload_impl(obj: Any, *, max_str_len: int = 2000) -> Any:
    """Internal recursive secret redaction helper without telemetry emission."""
    if isinstance(obj, dict):
        redacted: dict[Any, Any] = {}
        for key, value in obj.items():
            key_str = str(key)
            if _SECRET_KEY_RE.search(key_str):
                if (
                    _NUMERIC_TOKEN_TELEMETRY_KEY_RE.fullmatch(key_str)
                    and not _NON_TOKEN_SECRET_KEY_RE.search(key_str)
                    and isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and (isinstance(value, int) or math.isfinite(value))
                ):
                    redacted[key] = value
                else:
                    redacted[key] = "[REDACTED]"
            else:
                redacted[key] = _redact_payload_impl(value, max_str_len=max_str_len)
        return redacted
    if isinstance(obj, list):
        return [_redact_payload_impl(item, max_str_len=max_str_len) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_redact_payload_impl(item, max_str_len=max_str_len) for item in obj)
    if isinstance(obj, str):
        return redact_secret_text(obj, max_len=max_str_len)
    return obj


def redact_payload(obj: Any, *, max_str_len: int = 2000) -> Any:
    """Recursively redact secret keys and secret-bearing string values."""
    redacted = _redact_payload_impl(obj, max_str_len=max_str_len)
    _emit_comms_decision_effect(
        action="redact_payload",
        consumer_id="fractalpus.comms.router",
        activation_mechanism="fractalpus/comms/envelope.py:redact_payload",
        before="raw_payload",
        after="redacted_payload",
        receipt_id="redact_payload",
        effective=True,
    )
    return redacted


class EnvelopeKind(str, Enum):
    BLOCKED = "BLOCKED"
    GLOB_REQUEST = "GLOB_REQUEST"
    CONTRACT_CHANGE = "CONTRACT_CHANGE"
    PR_READY = "PR_READY"
    MERGED = "MERGED"
    DONE = "DONE"
    HANDOFF = "HANDOFF"
    HEARTBEAT_ALERT = "HEARTBEAT_ALERT"
    PROGRESS = "PROGRESS"
    DIGEST = "DIGEST"


class EnvelopePriority(str, Enum):
    URGENT = "URGENT"
    NORMAL = "NORMAL"
    DIGEST = "DIGEST"


DEFAULT_PRIORITY_BY_KIND: dict[EnvelopeKind, EnvelopePriority] = {
    EnvelopeKind.BLOCKED: EnvelopePriority.URGENT,
    EnvelopeKind.GLOB_REQUEST: EnvelopePriority.URGENT,
    EnvelopeKind.CONTRACT_CHANGE: EnvelopePriority.URGENT,
    EnvelopeKind.HEARTBEAT_ALERT: EnvelopePriority.URGENT,
    EnvelopeKind.HANDOFF: EnvelopePriority.URGENT,
    EnvelopeKind.PR_READY: EnvelopePriority.NORMAL,
    EnvelopeKind.DONE: EnvelopePriority.NORMAL,
    EnvelopeKind.MERGED: EnvelopePriority.DIGEST,
    EnvelopeKind.PROGRESS: EnvelopePriority.DIGEST,
    EnvelopeKind.DIGEST: EnvelopePriority.DIGEST,
}


def _coerce_kind(value: EnvelopeKind | str) -> EnvelopeKind:
    if isinstance(value, EnvelopeKind):
        return value
    if not isinstance(value, str):
        raise ValueError(f"Invalid envelope kind: {value!r}")
    normalized = value.strip().upper().replace("-", "_").replace(" ", "_")
    for member in EnvelopeKind:
        if member.name == normalized or member.value.upper() == normalized:
            return member
    raise ValueError(f"Unknown envelope kind: {value!r}")


def _coerce_priority(value: EnvelopePriority | str) -> EnvelopePriority:
    if isinstance(value, EnvelopePriority):
        return value
    if not isinstance(value, str):
        raise ValueError(f"Invalid envelope priority: {value!r}")
    normalized = value.strip().upper().replace("-", "_").replace(" ", "_")
    for member in EnvelopePriority:
        if member.name == normalized or member.value.upper() == normalized:
            return member
    raise ValueError(f"Unknown envelope priority: {value!r}")


def _assert_finite_payload(obj: Any, path: str = "payload") -> None:
    """Recursively reject non-finite floats (NaN/Inf) inside envelope payloads."""
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float at {path}: {obj!r}")
    elif isinstance(obj, dict):
        for key, value in obj.items():
            _assert_finite_payload(value, f"{path}.{key}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_finite_payload(item, f"{path}[{idx}]")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _compute_idempotency_key(
    to: str,
    kind: EnvelopeKind,
    sender_cid: str,
    correlation_id: str,
    message: str,
    payload: dict[str, Any],
) -> str:
    canonical = json.dumps(
        {
            "to": to,
            "kind": kind.value,
            "sender_cid": sender_cid,
            "correlation_id": correlation_id,
            "message": message,
            "payload": payload,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class CommsEnvelopeV1:
    to: str
    kind: EnvelopeKind | str
    priority: EnvelopePriority | str | None = None
    message: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    sender_cid: str = ""
    sender_role: str = ""
    sender_slot: str = ""
    envelope_id: str = ""
    timestamp_utc: str = ""
    idempotency_key: str = ""
    correlation_id: str = ""
    ttl_s: int | None = None
    schema_version: str = "1.0"

    def __post_init__(self) -> None:
        self.kind = _coerce_kind(self.kind)
        if self.priority is None or (isinstance(self.priority, str) and not self.priority.strip()):
            self.priority = DEFAULT_PRIORITY_BY_KIND[self.kind]
        else:
            self.priority = _coerce_priority(self.priority)

        if isinstance(self.to, str):
            self.to = self.to.strip()

        self.message = redact_secret_text(self.message, max_len=2000)
        if isinstance(self.payload, dict):
            self.payload = _redact_payload_impl(self.payload)

        self.sender_cid = redact_secret_text(self.sender_cid, max_len=240) if self.sender_cid else ""
        self.sender_role = redact_secret_text(self.sender_role, max_len=240) if self.sender_role else ""
        self.sender_slot = redact_secret_text(self.sender_slot, max_len=240) if self.sender_slot else ""
        self.correlation_id = (
            redact_secret_text(self.correlation_id, max_len=240) if self.correlation_id else ""
        )

        if not self.envelope_id:
            self.envelope_id = uuid.uuid4().hex
        if not self.timestamp_utc:
            self.timestamp_utc = _utc_now_iso()

        self.validate()

        if not self.idempotency_key:
            self.idempotency_key = _compute_idempotency_key(
                to=self.to,
                kind=self.kind,
                sender_cid=self.sender_cid,
                correlation_id=self.correlation_id,
                message=self.message,
                payload=self.payload,
            )

    def validate(self) -> None:
        if not isinstance(self.schema_version, str) or not self.schema_version.strip():
            raise ValueError("Envelope 'schema_version' must be a non-empty string")
        if not isinstance(self.to, str) or not self.to.strip():
            raise ValueError("Envelope 'to' must be a non-empty string")
        if not isinstance(self.kind, EnvelopeKind):
            raise ValueError(f"Envelope 'kind' must be an EnvelopeKind, got {self.kind!r}")
        if not isinstance(self.priority, EnvelopePriority):
            raise ValueError(f"Envelope 'priority' must be an EnvelopePriority, got {self.priority!r}")
        if not isinstance(self.message, str):
            raise ValueError("Envelope 'message' must be a str")
        for field_name in (
            "envelope_id",
            "timestamp_utc",
            "idempotency_key",
            "correlation_id",
            "sender_cid",
            "sender_role",
            "sender_slot",
        ):
            if not isinstance(getattr(self, field_name), str):
                raise ValueError(f"Envelope '{field_name}' must be a str")
        if not isinstance(self.payload, dict):
            raise ValueError("Envelope 'payload' must be a dict")
        _assert_finite_payload(self.payload)
        if self.ttl_s is not None:
            if isinstance(self.ttl_s, bool) or not isinstance(self.ttl_s, int) or self.ttl_s <= 0:
                raise ValueError("Envelope 'ttl_s' must be None or a positive int")

    def to_dict(self) -> dict[str, Any]:
        kind_val = self.kind.value if isinstance(self.kind, EnvelopeKind) else str(self.kind)
        priority_val = (
            self.priority.value
            if isinstance(self.priority, EnvelopePriority)
            else str(self.priority or "")
        )
        return {
            "schema_version": self.schema_version,
            "envelope_id": self.envelope_id,
            "timestamp_utc": self.timestamp_utc,
            "idempotency_key": self.idempotency_key,
            "correlation_id": self.correlation_id,
            "to": self.to,
            "kind": kind_val,
            "priority": priority_val,
            "message": self.message,
            "payload": self.payload,
            "sender_cid": self.sender_cid,
            "sender_role": self.sender_role,
            "sender_slot": self.sender_slot,
            "ttl_s": self.ttl_s,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CommsEnvelopeV1:
        if not isinstance(data, dict):
            raise ValueError("CommsEnvelopeV1.from_dict expects a dict")
        raw_message = data.get("message", "")
        if "message" in data and raw_message is not None and not isinstance(raw_message, str):
            raise ValueError("CommsEnvelopeV1 'message' must be a str")
        if raw_message is None or not raw_message.strip():
            raw_body = data.get("body", "")
            if isinstance(raw_body, str) and raw_body.strip():
                raw_message = raw_body
            elif raw_message is None:
                raw_message = ""
        raw_payload = data.get("payload")
        if raw_payload is None:
            payload: dict[str, Any] = {}
        elif isinstance(raw_payload, dict):
            payload = raw_payload
        else:
            raise ValueError("CommsEnvelopeV1 'payload' must be a dict")
        return cls(
            to=data.get("to", ""),
            kind=data.get("kind", ""),
            priority=data.get("priority"),
            message=raw_message,
            payload=payload,
            sender_cid=data.get("sender_cid", ""),
            sender_role=data.get("sender_role", ""),
            sender_slot=data.get("sender_slot", ""),
            envelope_id=data.get("envelope_id", ""),
            timestamp_utc=data.get("timestamp_utc", ""),
            idempotency_key=data.get("idempotency_key", ""),
            correlation_id=data.get("correlation_id", ""),
            ttl_s=data.get("ttl_s"),
            schema_version=data.get("schema_version", "1.0"),
        )

    def render_push_text(self) -> str:
        priority_str = (
            self.priority.value
            if isinstance(self.priority, EnvelopePriority)
            else str(self.priority)
        )
        kind_str = self.kind.value if isinstance(self.kind, EnvelopeKind) else str(self.kind)
        sender_parts = [p for p in (self.sender_role, self.sender_slot, self.sender_cid) if p]
        sender_str = "/".join(sender_parts) if sender_parts else "unknown"

        header = (
            f"[COMMS:{priority_str}:{kind_str}] "
            f"to={self.to} from={sender_str} id={self.envelope_id}"
        )
        lines = [header]
        if self.message:
            lines.append(self.message)
        if self.payload:
            compact_payload = json.dumps(
                self.payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                default=str,
            )
            if len(compact_payload) > 400:
                compact_payload = compact_payload[:397] + "..."
            lines.append(f"payload={compact_payload}")
        rendered = "\n".join(lines)
        _emit_comms_decision_effect(
            action="render_push_text",
            consumer_id="fractalpus.comms.router",
            activation_mechanism="fractalpus/comms/envelope.py:CommsEnvelopeV1.render_push_text",
            before="envelope_object",
            after=f"rendered_len:{len(rendered)}",
            receipt_id=self.envelope_id,
            effective=bool(rendered),
        )
        return rendered


def make_envelope(
    to: str,
    kind: EnvelopeKind | str,
    *,
    priority: EnvelopePriority | str | None = None,
    message: str = "",
    payload: dict[str, Any] | None = None,
    sender_cid: str = "",
    sender_role: str = "",
    sender_slot: str = "",
    envelope_id: str = "",
    timestamp_utc: str = "",
    idempotency_key: str = "",
    correlation_id: str = "",
    ttl_s: int | None = None,
    schema_version: str = "1.0",
) -> CommsEnvelopeV1:
    """Convenience factory for constructing a validated, redacted `CommsEnvelopeV1`."""
    env = CommsEnvelopeV1(
        to=to,
        kind=kind,
        priority=priority,
        message=message,
        payload={} if payload is None else payload,
        sender_cid=sender_cid,
        sender_role=sender_role,
        sender_slot=sender_slot,
        envelope_id=envelope_id,
        timestamp_utc=timestamp_utc,
        idempotency_key=idempotency_key,
        correlation_id=correlation_id,
        ttl_s=ttl_s,
        schema_version=schema_version,
    )
    _emit_comms_decision_effect(
        action="make_envelope",
        consumer_id="fractalpus.comms.router",
        activation_mechanism="fractalpus/comms/envelope.py:make_envelope",
        before="envelope_spec",
        after=f"envelope:{env.kind.value}:{env.priority.value}",
        receipt_id=env.envelope_id,
        effective=True,
    )
    return env
