"""Comms v2 priority router and live/inbox delivery engine.

Routes CommsEnvelopeV1 messages according to priority and kind:
- DIGEST priority (MERGED, PROGRESS, DIGEST): coalesced onto the digest blackboard
  without waking @l0 on individual ticks; flushed into one DIGEST envelope on
  milestone batch size or wave_complete=True.
- NORMAL priority PR_READY: routed to #pr-ready subscribers (default @cos) without
  waking @l0 when at least one non-@l0 subscriber exists; fail-open fallback to @l0
  only when zero non-@l0 recipients resolve.
- NORMAL priority DONE: routed to envelope.to (@parent, falling back to @l0 if
  unresolved).
- URGENT priority (BLOCKED, GLOB_REQUEST, CONTRACT_CHANGE, HEARTBEAT_ALERT,
  HANDOFF): immediate dispatch to ALL resolved recipients, spooling to durable
  .ops/bus_inbox/ on any transient failure or unresolved logical role.

Pure Python 3.10+ stdlib only, LF line endings, zero import-time side effects.
"""

from __future__ import annotations

import errno
import math
import os
import re
import time
import urllib.error
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus.comms.coalescer import DEFAULT_MILESTONE_BATCH_SIZE, DigestCoalescer
from fractalpus.comms.directory import (
    is_idempotency_key_acked,
    record_acked_idempotency_key,
    resolve_address,
    resolve_comms_ops_dir,
    spool_to_inbox,
)
from fractalpus.comms.envelope import (
    CommsEnvelopeV1,
    EnvelopeKind,
    EnvelopePriority,
    make_envelope,
    redact_payload,
)
from fractalpus.comms.pheromone_digest_cache import (
    compute_digest_sha256,
    get_default_cache,
)
from fractalpus.infra.resilience import ErrorClass, classify_error

__all__ = [
    "clear_endpoint_circuit",
    "default_live_transport",
    "is_connection_refused_error",
    "is_endpoint_circuit_open",
    "record_endpoint_refusal",
    "route_envelope",
    "send_comms_message",
]

_DEFAULT_DEAD_ENDPOINT_TTL_S = 120.0
_DEAD_ENDPOINT_TTL_ENV = "FRACTALPUS_COMMS_DEAD_ENDPOINT_TTL_S"
_DEAD_ENDPOINTS_FILENAME = "comms_dead_endpoints.json"
_CONN_REFUSED_TEXT_RE = re.compile(
    r"(?i)(?:winerror\s*10061|\b10061\b|\beconnrefused\b|connectionrefusederror|connection\s+refused)"
)

_ANTIGRAVITY_ENV_VARS = (
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_API_BASE",
    "ANTIGRAVITY_SOCKET",
    "ANTIGRAVITY_LS_ADDRESS",
    "ANTIGRAVITY_CSRF_TOKEN",
)

_INACTIVE_ANCESTOR_STATES = frozenset({
    "retired",
    "archived",
    "completed",
    "closed",
    "done",
    "canceled",
    "cancelled",
    "dead",
    "superseded",
    "terminated",
})

_SECRET_TEXT_PATTERNS = (
    re.compile(r"(?i)(gh[pousr]_[A-Za-z0-9_]{10,})"),
    re.compile(r"(?i)(sk-[A-Za-z0-9_-]{12,})"),
    re.compile(r"(?i)(AIza[0-9A-Za-z_-]{20,})"),
    re.compile(r"(?i)(Bearer\s+[A-Za-z0-9._~+/=-]{8,})"),
    re.compile(
        r"(?i)\b(api[_-]?key|token|secret|password|passwd|pwd|private[_-]?key|"
        r"access[_-]?token|auth[_-]?token|client[_-]?secret)\s*([:=])\s*([^\s,;\"']+)"
    ),
)


def _fallback_redact_secret_text(text: str, max_len: int = 240) -> str:
    cleaned = str(text or "")
    for pat in _SECRET_TEXT_PATTERNS:
        if pat.groups >= 3:
            cleaned = pat.sub(r"\1\2[REDACTED]", cleaned)
        else:
            cleaned = pat.sub("[REDACTED]", cleaned)
    if max_len > 0 and len(cleaned) > max_len:
        return cleaned[: max(0, max_len - 3)] + "..."
    return cleaned


try:
    from hooks._hook_envelope import (  # type: ignore[import-not-found]
        redact_secret_text,
    )
except Exception:
    redact_secret_text = _fallback_redact_secret_text


def _parse_positive_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        parsed = float(value)
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            parsed = float(raw)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(parsed) or parsed <= 0.0:
        return None
    return parsed


def _resolve_dead_endpoint_ttl_s(ttl_s: float | int | None = None) -> float:
    parsed = _parse_positive_finite_float(ttl_s)
    if parsed is not None:
        return parsed
    env_parsed = _parse_positive_finite_float(os.environ.get(_DEAD_ENDPOINT_TTL_ENV))
    if env_parsed is not None:
        return env_parsed
    return _DEFAULT_DEAD_ENDPOINT_TTL_S


def _dead_endpoints_path(ops_dir: str | Path | None = None) -> Path:
    return resolve_comms_ops_dir(ops_dir) / _DEAD_ENDPOINTS_FILENAME


def _load_dead_endpoints(path: Path) -> dict[str, dict[str, Any]]:
    raw = get_default_cache().load_json_cached(path, default=None)
    if not isinstance(raw, dict):
        return {}
    raw_entries = raw.get("endpoints")
    if not isinstance(raw_entries, dict):
        return {}
    return {
        str(k): dict(v)
        for k, v in raw_entries.items()
        if isinstance(k, str) and k.strip() and isinstance(v, dict)
    }


def _save_dead_endpoints(path: Path, entries: dict[str, dict[str, Any]]) -> None:
    try:
        payload = {"schema_version": "1.0", "endpoints": entries}
        get_default_cache().persist_json(path, payload, indent=2, sort_keys=True)
    except (OSError, ValueError, TypeError):
        pass


def _prune_expired_dead_endpoints(
    entries: dict[str, dict[str, Any]],
    curr: float,
) -> tuple[dict[str, dict[str, Any]], bool]:
    active: dict[str, dict[str, Any]] = {}
    pruned = False
    for key, entry in entries.items():
        expires_at = entry.get("expires_at_epoch")
        if (
            not isinstance(expires_at, bool)
            and isinstance(expires_at, (int, float))
            and math.isfinite(float(expires_at))
            and curr < float(expires_at)
        ):
            active[key] = entry
        else:
            pruned = True
    return active, pruned


def is_connection_refused_error(exc_or_text: Any) -> bool:
    """Return True if an exception, dict payload, or error string indicates connection refused."""
    seen: set[int] = set()

    def _check(item: Any) -> bool:
        if item is None:
            return False
        obj_id = id(item)
        if obj_id in seen:
            return False
        seen.add(obj_id)

        if isinstance(item, ConnectionRefusedError):
            return True
        if isinstance(item, OSError) and (
            item.errno == errno.ECONNREFUSED or getattr(item, "winerror", None) == 10061
        ):
            return True
        if isinstance(item, urllib.error.URLError) and _check(item.reason):
            return True
        if isinstance(item, BaseException):
            if _CONN_REFUSED_TEXT_RE.search(str(item)):
                return True
            if _check(item.__cause__):
                return True
            return bool(_check(item.__context__))
        if isinstance(item, dict):
            return _check(item.get("error")) or _check(item.get("reason"))
        if isinstance(item, str):
            return bool(_CONN_REFUSED_TEXT_RE.search(item))
        return False

    return _check(exc_or_text)


def is_endpoint_circuit_open(
    endpoint_key: str,
    *,
    ops_dir: str | Path | None = None,
    now: float | None = None,
) -> bool:
    """Return True if the dead-endpoint circuit breaker is currently open for endpoint_key."""
    key = str(endpoint_key or "").strip()
    if not key:
        return False
    curr = float(now) if now is not None else time.time()
    path = _dead_endpoints_path(ops_dir)
    entries = _load_dead_endpoints(path)
    if not entries:
        return False
    active, pruned = _prune_expired_dead_endpoints(entries, curr)
    if pruned:
        _save_dead_endpoints(path, active)
    entry = active.get(key)
    if entry is None:
        return False
    return curr < float(entry["expires_at_epoch"])


def record_endpoint_refusal(
    endpoint_key: str,
    *,
    ops_dir: str | Path | None = None,
    ttl_s: float | None = None,
    reason: str = "connection_refused",
    now: float | None = None,
) -> dict[str, Any]:
    """Open or extend the dead-endpoint circuit breaker for endpoint_key."""
    key = str(endpoint_key or "").strip()
    resolved_ttl = _resolve_dead_endpoint_ttl_s(ttl_s)
    curr = float(now) if now is not None else time.time()
    expires_at = curr + resolved_ttl
    safe_reason = redact_secret_text(str(reason or "connection_refused"), max_len=240)
    path = _dead_endpoints_path(ops_dir)
    entries = _load_dead_endpoints(path)
    active, _ = _prune_expired_dead_endpoints(entries, curr)

    prev = active.get(key)
    prev_count = 0
    if isinstance(prev, dict):
        raw_count = prev.get("refusal_count")
        if isinstance(raw_count, int) and not isinstance(raw_count, bool) and raw_count > 0:
            prev_count = raw_count

    entry: dict[str, Any] = {
        "endpoint_key": key,
        "reason": safe_reason,
        "refusal_count": prev_count + 1,
        "recorded_at_epoch": curr,
        "expires_at_epoch": expires_at,
        "ttl_s": resolved_ttl,
    }
    if key:
        active[key] = entry
        _save_dead_endpoints(path, active)
    return entry


def clear_endpoint_circuit(
    endpoint_key: str,
    *,
    ops_dir: str | Path | None = None,
) -> bool:
    """Clear the dead-endpoint circuit breaker entry for endpoint_key if present."""
    key = str(endpoint_key or "").strip()
    if not key:
        return False
    path = _dead_endpoints_path(ops_dir)
    entries = _load_dead_endpoints(path)
    if key not in entries:
        return False
    entries.pop(key, None)
    _save_dead_endpoints(path, entries)
    return True


def _coerce_envelope(envelope: CommsEnvelopeV1 | dict[str, Any]) -> CommsEnvelopeV1:
    if isinstance(envelope, CommsEnvelopeV1):
        return envelope
    if isinstance(envelope, dict):
        return CommsEnvelopeV1.from_dict(envelope)
    raise TypeError(f"Expected CommsEnvelopeV1 or dict, got {type(envelope).__name__}")


def _is_l0_recipient(recipient: dict[str, Any]) -> bool:
    logical_key = str(recipient.get("logical_key") or "").strip().lower()
    role = str(recipient.get("role") or "").strip().lower()
    slot = str(recipient.get("slot") or "").strip().lower()
    return logical_key == "@l0" or role == "l0" or slot == "l0"


def _is_recipient_inactive(recipient: dict[str, Any]) -> bool:
    """Return True if a recipient record is archived, retired, or otherwise inactive."""
    if bool(recipient.get("archived")):
        return True
    if str(recipient.get("retired_utc") or recipient.get("archived_utc") or "").strip():
        return True
    for key in ("status", "state"):
        val = str(recipient.get(key) or "").strip().lower()
        if val in _INACTIVE_ANCESTOR_STATES:
            return True
    return False


def _walk_to_live_ancestors(
    recipients: list[dict[str, Any]],
    *,
    ops_dir: Path,
    shifts_dirs: list[Path] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Auto-walk parent_cid for inactive/retired recipients to the first live unarchived ancestor."""
    if not recipients:
        return [], False

    try:
        from fractalpus.comms.directory import load_directory
    except ImportError:
        load_directory = None  # type: ignore[assignment]

    dir_entries: dict[str, Any] = {}
    if load_directory is not None:
        try:
            loaded = load_directory(ops_dir=ops_dir)
            if isinstance(loaded, dict):
                raw_entries = loaded.get("entries")
                if isinstance(raw_entries, dict):
                    dir_entries = raw_entries
        except (OSError, ValueError, TypeError):
            dir_entries = {}

    def _find_entry_for_cid(cid: str) -> dict[str, Any] | None:
        if not cid:
            return None
        for entry in dir_entries.values():
            if isinstance(entry, dict) and str(entry.get("conversation_id") or "").strip() == cid:
                return entry
        return None

    live_results: list[dict[str, Any]] = []
    seen_live_cids: set[str] = set()
    walked_any = False

    for rec in recipients:
        cid = str(rec.get("conversation_id") or "").strip()
        dir_entry = _find_entry_for_cid(cid) if cid else None
        is_inactive = _is_recipient_inactive(rec) or (
            dir_entry is not None and _is_recipient_inactive(dir_entry)
        )
        if not is_inactive:
            if cid and cid in seen_live_cids:
                continue
            if cid:
                seen_live_cids.add(cid)
            live_results.append(rec)
            continue

        visited: set[str] = set()
        curr_cid = str(rec.get("conversation_id") or "").strip()
        if curr_cid:
            visited.add(curr_cid)
        next_parent = str(
            rec.get("parent_cid") or rec.get("parent_conversation_id") or ""
        ).strip()
        if not next_parent and curr_cid:
            entry = _find_entry_for_cid(curr_cid)
            if entry is not None:
                next_parent = str(
                    entry.get("parent_cid") or entry.get("parent_conversation_id") or ""
                ).strip()

        found_live = False
        while next_parent and next_parent not in visited:
            visited.add(next_parent)
            walked_any = True
            resolved_parent = resolve_address(
                next_parent,
                ops_dir=ops_dir,
                shifts_dirs=shifts_dirs,
            )
            parent_entry = _find_entry_for_cid(next_parent)
            if parent_entry is not None and _is_recipient_inactive(parent_entry):
                next_parent = str(
                    parent_entry.get("parent_cid")
                    or parent_entry.get("parent_conversation_id")
                    or ""
                ).strip()
                continue
            if resolved_parent:
                active_parent = [p for p in resolved_parent if not _is_recipient_inactive(p)]
                if active_parent:
                    for p in active_parent:
                        pcid = str(p.get("conversation_id") or "").strip()
                        if pcid and pcid in seen_live_cids:
                            continue
                        if pcid:
                            seen_live_cids.add(pcid)
                        annotated = dict(p)
                        annotated["routed_via_ancestor_walk"] = True
                        if curr_cid:
                            annotated["original_inactive_cid"] = curr_cid
                        live_results.append(annotated)
                    found_live = True
                    break
                next_parent = str(
                    resolved_parent[0].get("parent_cid")
                    or resolved_parent[0].get("parent_conversation_id")
                    or (parent_entry.get("parent_cid") if parent_entry else "")
                    or ""
                ).strip()
            elif parent_entry is not None:
                pcid = str(parent_entry.get("conversation_id") or "").strip()
                if not pcid or pcid not in seen_live_cids:
                    if pcid:
                        seen_live_cids.add(pcid)
                    annotated = dict(parent_entry)
                    annotated["routed_via_ancestor_walk"] = True
                    if curr_cid:
                        annotated["original_inactive_cid"] = curr_cid
                    live_results.append(annotated)
                found_live = True
                break
            else:
                break

        if not found_live:
            live_results.append(rec)

    return live_results, walked_any


def _record_comms_push_receipt(
    ops_dir: Path,
    *,
    envelope: CommsEnvelopeV1,
    delivery_state: str,
    deliveries: list[dict[str, Any]],
    pushed_count: int,
    spooled_count: int,
) -> None:
    """Persist true delivery status into <ops_dir>/comms_push_receipts/."""
    import json
    from datetime import datetime, timezone

    receipts_dir = ops_dir / "comms_push_receipts"
    try:
        receipts_dir.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(envelope.envelope_id or "unknown")).strip("._-") or "unknown"
        receipt_path = receipts_dir / f"{safe_id}.json"
        payload = {
            "schema_version": "1.0",
            "envelope_id": envelope.envelope_id,
            "idempotency_key": envelope.idempotency_key,
            "kind": envelope.kind.value,
            "priority": envelope.priority.value,
            "to": envelope.to,
            "sender_cid": envelope.sender_cid,
            "delivery_state": delivery_state,
            "pushed_count": int(pushed_count),
            "spooled_count": int(spooled_count),
            "deliveries": redact_payload(deliveries),
            "recorded_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        tmp_path = receipts_dir / f".{safe_id}.{os.getpid()}.tmp"
        tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp_path, receipt_path)
    except (OSError, ValueError, TypeError):
        return


_VALID_ERROR_CLASS_VALUES = frozenset(member.value for member in ErrorClass)
_STATUS_CODE_RE = re.compile(r"\b(?:http[/\s]*|status[\s:=]*)(\d{3})\b", re.IGNORECASE)
_DEAD_TARGET_STATUS_CODES = frozenset({404, 410})
_DEAD_TARGET_ERROR_RE = re.compile(
    r"\b(?:404|410|not[\s_-]*found|archived|retired|dead|terminated|gone|no\s+such\s+conversation)\b",
    re.IGNORECASE,
)


def _is_dead_target_failure(
    result: Any,
    error_text: str,
    status_code: int | None,
) -> bool:
    """Return True when a transport failure indicates HTTP 404/410 or a dead/archived target."""
    if status_code in _DEAD_TARGET_STATUS_CODES:
        return True
    if error_text and _DEAD_TARGET_ERROR_RE.search(error_text):
        return True
    if isinstance(result, dict):
        reason = str(result.get("reason") or "").strip()
        if reason and _DEAD_TARGET_ERROR_RE.search(reason):
            return True
    return False


def _build_delivery_receipt(
    *,
    original_recipient: str,
    fallback_ancestor: str | None = None,
    status: str = "spooled",
    http_status: int | None = None,
    reason: str = "",
    attempt_count: int = 0,
) -> dict[str, Any]:
    """Build a structured delivery receipt for push transport observability."""
    return {
        "original_recipient": str(original_recipient or ""),
        "fallback_ancestor": str(fallback_ancestor) if fallback_ancestor else None,
        "status": str(status),
        "http_status": http_status,
        "reason": redact_secret_text(str(reason or ""), max_len=240),
        "attempt_count": int(attempt_count),
    }


def _validate_positive_int(name: str, value: Any) -> int:
    """Validate that value is a strictly positive non-bool integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int (got {value!r})")
    return value


def _extract_status_code_from_result(result: Any, error_text: str) -> int | None:
    """Extract an integer HTTP status code from a transport result dict or error text."""
    if isinstance(result, dict):
        for key in ("http_status", "status_code", "status", "code"):
            val = result.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and 100 <= val <= 599:
                return val
    if error_text:
        match = _STATUS_CODE_RE.search(error_text)
        if match:
            code = int(match.group(1))
            if 100 <= code <= 599:
                return code
    return None


def _classify_transport_error(
    exc: BaseException | None,
    error_text: str = "",
    status_code: int | None = None,
) -> ErrorClass:
    """Classify a transport failure exception or error text via infra.resilience."""
    return classify_error(
        exc if exc is not None else RuntimeError(error_text or "transport_failed"),
        status_code=status_code,
    )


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
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.comms.router"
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
            ops_dir=ops_dir,
        )
    except Exception:
        return None


def default_live_transport(
    cid: str, text: str, envelope: CommsEnvelopeV1
) -> dict[str, Any]:
    """Fail-open live delivery via org_bus conversation service; never fakes success."""
    del envelope
    target_cid = str(cid or "").strip()

    def _finish_transport(res: dict[str, Any]) -> dict[str, Any]:
        detail = {"error_class": str(res["error_class"])} if "error_class" in res else None
        _emit_comms_decision_effect(
            action="default_live_transport",
            consumer_id="fractalpus.bus.conversation_service",
            activation_mechanism="fractalpus/comms/router.py:default_live_transport",
            before=f"cid:{target_cid or 'empty'}",
            after=str(res.get("transport") or "unavailable"),
            receipt_id=str(res.get("cid") or target_cid or "empty_cid"),
            effective=bool(res.get("ok")),
            crashed=False,
            ops_dir=None,
            detail=detail,
        )
        return res

    if not target_cid:
        err_text = "empty_conversation_id"
        err_class = _classify_transport_error(None, err_text)
        return _finish_transport(
            {
                "ok": False,
                "transport": "unavailable",
                "error": err_text,
                "error_class": err_class.value,
            }
        )

    env_present = any(bool(os.environ.get(name, "").strip()) for name in _ANTIGRAVITY_ENV_VARS)
    try:
        from fractalpus.bus import resolve_org_bus

        bus_mod = resolve_org_bus()
    except Exception as exc:
        err_class = _classify_transport_error(exc)
        return _finish_transport(
            {
                "ok": False,
                "transport": "unavailable",
                "error": redact_secret_text(f"bus_unavailable: {exc}", max_len=240),
                "error_class": err_class.value,
            }
        )

    send_fn = getattr(bus_mod, "send_conversation_message", None)
    if not callable(send_fn):
        err_text = "send_conversation_message_unavailable"
        err_class = _classify_transport_error(None, err_text)
        return _finish_transport(
            {
                "ok": False,
                "transport": "unavailable",
                "error": err_text,
                "error_class": err_class.value,
            }
        )

    if not env_present and not hasattr(bus_mod, "_force_live_transport_in_tests"):
        # Attempt call only if bus is configured or explicitly mocked; fail-open on error.
        pass

    safe_text = redact_secret_text(text, max_len=4000)
    try:
        result = send_fn(target_cid, safe_text, allow_file_inbox=False)
    except Exception as exc:
        err_class = _classify_transport_error(exc)
        return _finish_transport(
            {
                "ok": False,
                "transport": "unavailable",
                "error": redact_secret_text(str(exc), max_len=240),
                "error_class": err_class.value,
            }
        )

    if result is True or (
        isinstance(result, dict)
        and (
            result.get("ok") is True
            or (result.get("sent") is True and result.get("ok") is not False)
        )
    ):
        transport_name = (
            str(result.get("transport") or "conversation_service")
            if isinstance(result, dict)
            else "conversation_service"
        )
        return _finish_transport(
            {
                "ok": True,
                "transport": transport_name,
                "cid": target_cid,
            }
        )

    err_detail = (
        result.get("error")
        if isinstance(result, dict) and result.get("error")
        else f"delivery_failed:{type(result).__name__}"
    )
    err_text = str(err_detail)
    status_code = _extract_status_code_from_result(result, err_text)
    err_class = _classify_transport_error(None, err_text, status_code=status_code)
    err_payload: dict[str, Any] = {
        "ok": False,
        "transport": "unavailable",
        "error": redact_secret_text(err_text, max_len=240),
        "error_class": err_class.value,
    }
    if isinstance(result, dict) and result.get("circuit_open") is True:
        err_payload["circuit_open"] = True
    if status_code is not None:
        err_payload["http_status"] = status_code
    return _finish_transport(err_payload)


def _compute_delivery_state(
    deliveries: list[dict[str, Any]],
    pushed_count: int,
    spooled_count: int,
) -> str:
    if pushed_count > 0:
        return "pushed_live"
    if spooled_count > 0:
        return "spooled_inbox"
    if any(d.get("state") == "duplicate_suppressed" for d in deliveries):
        return "duplicate_suppressed"
    return "spooled_inbox"


def _deliver_to_recipients(
    envelope: CommsEnvelopeV1,
    recipients: list[dict[str, Any]],
    *,
    fallback_spool_key: str,
    ops_dir: Path,
    transport: Callable[[str, str, CommsEnvelopeV1], dict[str, Any]],
    shifts_dirs: list[Path] | None = None,
) -> tuple[list[dict[str, Any]], int, int, bool]:
    """Dispatch envelope to all resolved recipients, falling back on HTTP 404/dead targets."""
    push_text = envelope.render_push_text()
    deliveries: list[dict[str, Any]] = []
    pushed_count = 0
    spooled_count = 0
    woke_l0 = False

    if not recipients:
        spool_key = fallback_spool_key or envelope.to or "@l0"
        spool_res = spool_to_inbox(
            spool_key,
            envelope,
            ops_dir=ops_dir,
            reason="unresolved_recipient",
            logical_key=spool_key,
        )
        receipt = _build_delivery_receipt(
            original_recipient=spool_key,
            fallback_ancestor=None,
            status="spooled",
            http_status=None,
            reason="unresolved_recipient",
            attempt_count=0,
        )
        deliveries.append(
            {
                "recipient_key": spool_key,
                "conversation_id": "",
                "state": "spooled_inbox",
                "reason": "unresolved_recipient",
                "spool": redact_payload(spool_res),
                "delivery_receipt": receipt,
            }
        )
        return deliveries, 0, 1, False

    def _find_next_fallback(
        curr_rec: dict[str, Any],
        curr_cid: str,
        visited_cids: set[str],
    ) -> dict[str, Any] | None:
        synthetic_dead = {
            "conversation_id": curr_cid,
            "parent_cid": curr_rec.get("parent_cid") or curr_rec.get("parent_conversation_id") or "",
            "parent_conversation_id": curr_rec.get("parent_conversation_id") or curr_rec.get("parent_cid") or "",
            "status": "dead",
        }
        walked, _ = _walk_to_live_ancestors(
            [synthetic_dead],
            ops_dir=ops_dir,
            shifts_dirs=shifts_dirs,
        )
        for cand in walked:
            cand_cid = str(cand.get("conversation_id") or "").strip()
            if (
                cand_cid
                and cand_cid not in visited_cids
                and not _is_recipient_inactive(cand)
            ):
                return cand
        l0_candidates = resolve_address(
            "@l0",
            sender_cid=envelope.sender_cid,
            ops_dir=ops_dir,
            shifts_dirs=shifts_dirs,
        )
        for cand in l0_candidates:
            cand_cid = str(cand.get("conversation_id") or "").strip()
            if (
                cand_cid
                and cand_cid not in visited_cids
                and not _is_recipient_inactive(cand)
            ):
                annotated = dict(cand)
                annotated["routed_via_ancestor_walk"] = True
                annotated["fallback_to_l0"] = True
                return annotated
        return None

    for rec in recipients:
        cid = str(rec.get("conversation_id") or "").strip()
        logical_key = str(rec.get("logical_key") or cid or fallback_spool_key)
        original_recipient = str(rec.get("original_inactive_cid") or cid or logical_key).strip()
        used_fallback = bool(rec.get("routed_via_ancestor_walk"))

        if not cid:
            spool_res = spool_to_inbox(
                logical_key,
                envelope,
                ops_dir=ops_dir,
                reason="unresolved_cid",
                logical_key=logical_key,
            )
            spooled_count += 1
            receipt = _build_delivery_receipt(
                original_recipient=original_recipient,
                fallback_ancestor=None,
                status="spooled",
                http_status=None,
                reason="unresolved_cid",
                attempt_count=0,
            )
            deliveries.append(
                {
                    "recipient_key": logical_key,
                    "conversation_id": "",
                    "state": "spooled_inbox",
                    "reason": "unresolved_cid",
                    "spool": redact_payload(spool_res),
                    "delivery_receipt": receipt,
                }
            )
            continue

        if is_idempotency_key_acked(cid, envelope.idempotency_key, ops_dir=ops_dir):
            receipt = _build_delivery_receipt(
                original_recipient=original_recipient,
                fallback_ancestor=cid if used_fallback else None,
                status="delivered_fallback" if used_fallback else "delivered",
                http_status=None,
                reason="duplicate_suppressed",
                attempt_count=0,
            )
            deliveries.append(
                {
                    "recipient_key": logical_key,
                    "conversation_id": cid,
                    "state": "duplicate_suppressed",
                    "duplicate": True,
                    "delivery_receipt": receipt,
                }
            )
            continue

        curr_rec: dict[str, Any] | None = rec
        visited_cids: set[str] = set()
        attempt_count = 0
        last_err_msg = "transport_failed"
        last_status_code: int | None = None
        last_err_class_value = "unknown"
        delivered = False
        already_spooled = False
        conn_refused = False

        while curr_rec is not None:
            curr_cid = str(curr_rec.get("conversation_id") or "").strip()
            if not curr_cid or curr_cid in visited_cids:
                break
            visited_cids.add(curr_cid)

            if is_endpoint_circuit_open(curr_cid, ops_dir=ops_dir):
                curr_logical_key = str(
                    curr_rec.get("logical_key") or curr_cid or logical_key
                )
                spool_res = spool_to_inbox(
                    curr_cid,
                    envelope,
                    ops_dir=ops_dir,
                    reason="circuit_open_dead_endpoint",
                    logical_key=curr_logical_key,
                )
                spooled_count += 1
                receipt = _build_delivery_receipt(
                    original_recipient=original_recipient,
                    fallback_ancestor=(
                        curr_cid
                        if (used_fallback or curr_cid != original_recipient)
                        else None
                    ),
                    status="spooled",
                    http_status=None,
                    reason="circuit_open_dead_endpoint",
                    attempt_count=0,
                )
                deliveries.append(
                    {
                        "recipient_key": curr_logical_key,
                        "conversation_id": curr_cid,
                        "state": "spooled_inbox",
                        "reason": "circuit_open_dead_endpoint",
                        "circuit_open": True,
                        "attempt_count": 0,
                        "spool": redact_payload(spool_res),
                        "delivery_receipt": receipt,
                    }
                )
                already_spooled = True
                break

            attempt_count += 1

            try:
                transport_res = transport(curr_cid, push_text, envelope)
            except Exception as exc:
                if is_connection_refused_error(exc):
                    record_endpoint_refusal(
                        curr_cid,
                        ops_dir=ops_dir,
                        reason="connection_refused",
                    )
                    conn_refused = True
                err_class = _classify_transport_error(exc)
                transport_res = {
                    "ok": False,
                    "transport": "error",
                    "error": redact_secret_text(str(exc), max_len=240),
                    "error_class": err_class.value,
                }

            if isinstance(transport_res, dict) and transport_res.get("ok") is True:
                clear_endpoint_circuit(curr_cid, ops_dir=ops_dir)
                record_acked_idempotency_key(curr_cid, envelope.idempotency_key, ops_dir=ops_dir)
                pushed_count += 1
                if _is_l0_recipient(curr_rec):
                    woke_l0 = True
                is_fallback = used_fallback or (curr_cid != original_recipient)
                receipt = _build_delivery_receipt(
                    original_recipient=original_recipient,
                    fallback_ancestor=curr_cid if is_fallback else None,
                    status="delivered_fallback" if is_fallback else "delivered",
                    http_status=None,
                    reason="ok_fallback" if is_fallback else "ok",
                    attempt_count=attempt_count,
                )
                deliveries.append(
                    {
                        "recipient_key": str(curr_rec.get("logical_key") or curr_cid or logical_key),
                        "conversation_id": curr_cid,
                        "state": "pushed_live",
                        "transport": str(transport_res.get("transport") or "live"),
                        "result": redact_payload(transport_res),
                        "delivery_receipt": receipt,
                    }
                )
                delivered = True
                break

            err_msg = (
                str(transport_res.get("error") or "transport_failed")
                if isinstance(transport_res, dict)
                else "transport_failed"
            )
            if (
                not conn_refused
                and isinstance(transport_res, dict)
                and (
                    is_connection_refused_error(transport_res)
                    or is_connection_refused_error(err_msg)
                )
            ):
                record_endpoint_refusal(
                    curr_cid,
                    ops_dir=ops_dir,
                    reason="connection_refused",
                )
                conn_refused = True
            status_code = _extract_status_code_from_result(transport_res, err_msg)
            raw_error_class = (
                transport_res.get("error_class") if isinstance(transport_res, dict) else None
            )
            if status_code is not None:
                err_class_value = _classify_transport_error(
                    None, err_msg, status_code=status_code
                ).value
            elif isinstance(raw_error_class, ErrorClass):
                err_class_value = raw_error_class.value
            elif isinstance(raw_error_class, str) and raw_error_class in _VALID_ERROR_CLASS_VALUES:
                err_class_value = raw_error_class
            else:
                err_class_value = _classify_transport_error(
                    None, err_msg, status_code=None
                ).value

            last_err_msg = err_msg
            last_status_code = status_code
            last_err_class_value = err_class_value

            if _is_dead_target_failure(transport_res, err_msg, status_code):
                next_rec = _find_next_fallback(curr_rec, curr_cid, visited_cids)
                if next_rec is not None:
                    used_fallback = True
                    curr_rec = next_rec
                    continue
            break

        if not delivered and not already_spooled:
            spool_reason = (
                "connection_refused_circuit_opened"
                if conn_refused
                else "transport_failed"
            )
            spool_res = spool_to_inbox(
                cid,
                envelope,
                ops_dir=ops_dir,
                reason=spool_reason,
                logical_key=logical_key,
            )
            spooled_count += 1
            receipt = _build_delivery_receipt(
                original_recipient=original_recipient,
                fallback_ancestor=None,
                status="spooled",
                http_status=last_status_code,
                reason=last_err_msg,
                attempt_count=attempt_count,
            )
            delivery_entry: dict[str, Any] = {
                "recipient_key": logical_key,
                "conversation_id": cid,
                "state": "spooled_inbox",
                "reason": spool_reason,
                "error": redact_secret_text(last_err_msg, max_len=240),
                "error_class": last_err_class_value,
                "spool": redact_payload(spool_res),
                "delivery_receipt": receipt,
            }
            if conn_refused:
                delivery_entry["circuit_open"] = True
            deliveries.append(delivery_entry)

    return deliveries, pushed_count, spooled_count, woke_l0


def _summarize_delivery_receipt(deliveries: list[dict[str, Any]], to: str) -> dict[str, Any]:
    """Return the primary structured delivery receipt from a list of deliveries."""
    if deliveries:
        first = deliveries[0].get("delivery_receipt")
        if isinstance(first, dict):
            return dict(first)
    return _build_delivery_receipt(
        original_recipient=to,
        fallback_ancestor=None,
        status="spooled",
        http_status=None,
        reason="no_deliveries",
        attempt_count=0,
    )


def route_envelope(
    envelope: CommsEnvelopeV1 | dict[str, Any],
    *,
    ops_dir: str | Path | None = None,
    transport: Callable[[str, str, CommsEnvelopeV1], dict[str, Any]] | None = None,
    wave_complete: bool = False,
    milestone_batch_size: int = DEFAULT_MILESTONE_BATCH_SIZE,
    shifts_dirs: list[Path] | None = None,
) -> dict[str, Any]:
    """Route a CommsEnvelopeV1 according to priority, kind, and directory resolution."""
    _validate_positive_int("milestone_batch_size", milestone_batch_size)
    env = _coerce_envelope(envelope)
    resolved_ops_dir = resolve_comms_ops_dir(ops_dir)
    active_transport = transport if transport is not None else default_live_transport

    def _finish(result: dict[str, Any]) -> dict[str, Any]:
        _record_comms_push_receipt(
            resolved_ops_dir,
            envelope=env,
            delivery_state=str(result.get("delivery_state") or "unknown"),
            deliveries=list(result.get("deliveries") or []),
            pushed_count=int(result.get("pushed_count") or 0),
            spooled_count=int(result.get("spooled_count") or 0),
        )
        _emit_comms_decision_effect(
            action="route_envelope",
            consumer_id="fractalpus.bus.recipient_delivery",
            activation_mechanism="fractalpus/comms/router.py:route_envelope",
            before=f"unrouted:{env.priority.value}:{env.kind.value}",
            after=str(result.get("delivery_state") or "unknown"),
            receipt_id=str(result.get("flushed_envelope_id") or env.envelope_id),
            effective=result.get("delivery_state") != "duplicate_suppressed",
            crashed=False,
            ops_dir=resolved_ops_dir,
        )
        return result

    # 1. DIGEST priority (MERGED, PROGRESS, DIGEST): coalesce without waking @l0 on ticks.
    if env.priority == EnvelopePriority.DIGEST:
        coalescer = DigestCoalescer(
            ops_dir=resolved_ops_dir,
            milestone_batch_size=milestone_batch_size,
        )
        append_res = coalescer.append(env, wave_complete=wave_complete)
        try:
            digest_payload = {
                "envelope_id": env.envelope_id,
                "kind": env.kind.value,
                "to": env.to or "@l0",
                "should_flush": bool(append_res.get("should_flush")),
                "pending_count": append_res.get("pending_count"),
            }
            get_default_cache().record_pheromone_digest(
                f"digest:{resolved_ops_dir}:{env.to or '@l0'}",
                digest_payload,
                digest_sha256=compute_digest_sha256(digest_payload),
            )
        except (OSError, ValueError, TypeError):
            pass
        if not append_res["should_flush"]:
            return _finish(
                {
                    "ok": True,
                    "envelope_id": env.envelope_id,
                    "idempotency_key": env.idempotency_key,
                    "kind": env.kind.value,
                    "priority": env.priority.value,
                    "to": env.to,
                    "delivery_state": "coalesced_digest",
                    "deliveries": [],
                    "woke_l0": False,
                    "fallback_to_l0": False,
                    "spooled_count": 0,
                    "pushed_count": 0,
                    "coalesced": append_res,
                }
            )

        flush_reason = "wave_complete" if wave_complete else "milestone_batch"
        target = env.to or "@l0"
        flushed_env = coalescer.flush(
            reason=flush_reason,
            sender_cid=env.sender_cid,
            target=target,
        )
        if flushed_env is None:
            return _finish(
                {
                    "ok": True,
                    "envelope_id": env.envelope_id,
                    "idempotency_key": env.idempotency_key,
                    "kind": env.kind.value,
                    "priority": env.priority.value,
                    "to": env.to,
                    "delivery_state": "coalesced_digest",
                    "deliveries": [],
                    "woke_l0": False,
                    "fallback_to_l0": False,
                    "spooled_count": 0,
                    "pushed_count": 0,
                    "coalesced": append_res,
                }
            )

        recipients = resolve_address(
            target,
            sender_cid=env.sender_cid,
            ops_dir=resolved_ops_dir,
            shifts_dirs=shifts_dirs,
        )
        deliveries, pushed_count, spooled_count, woke_l0 = _deliver_to_recipients(
            flushed_env,
            recipients,
            fallback_spool_key=target,
            ops_dir=resolved_ops_dir,
            transport=active_transport,
        )
        delivery_state = _compute_delivery_state(deliveries, pushed_count, spooled_count)
        return _finish(
            {
                "ok": True,
                "envelope_id": env.envelope_id,
                "flushed_envelope_id": flushed_env.envelope_id,
                "idempotency_key": env.idempotency_key,
                "kind": env.kind.value,
                "priority": env.priority.value,
                "to": target,
                "delivery_state": delivery_state,
                "deliveries": deliveries,
                "woke_l0": woke_l0,
                "fallback_to_l0": False,
                "spooled_count": spooled_count,
                "pushed_count": pushed_count,
                "coalesced": append_res,
            }
        )

    # 2. NORMAL priority PR_READY: route to #pr-ready subscribers (default @cos)
    #    WITHOUT waking @l0 when at least one non-@l0 subscriber exists.
    fallback_to_l0 = False
    if env.priority == EnvelopePriority.NORMAL and env.kind == EnvelopeKind.PR_READY:
        pr_target = env.to or "#pr-ready"
        resolved = resolve_address(
            pr_target,
            sender_cid=env.sender_cid,
            ops_dir=resolved_ops_dir,
            shifts_dirs=shifts_dirs,
        )
        non_l0_recipients = [rec for rec in resolved if not _is_l0_recipient(rec)]
        if non_l0_recipients:
            recipients = non_l0_recipients
            fallback_spool_key = pr_target
        else:
            recipients = resolve_address(
                "@l0",
                sender_cid=env.sender_cid,
                ops_dir=resolved_ops_dir,
                shifts_dirs=shifts_dirs,
            )
            fallback_to_l0 = True
            fallback_spool_key = "@l0"

        deliveries, pushed_count, spooled_count, woke_l0 = _deliver_to_recipients(
            env,
            recipients,
            fallback_spool_key=fallback_spool_key,
            ops_dir=resolved_ops_dir,
            transport=active_transport,
        )
        delivery_state = _compute_delivery_state(deliveries, pushed_count, spooled_count)
        return _finish(
            {
                "ok": True,
                "envelope_id": env.envelope_id,
                "idempotency_key": env.idempotency_key,
                "kind": env.kind.value,
                "priority": env.priority.value,
                "to": env.to,
                "delivery_state": delivery_state,
                "deliveries": deliveries,
                "woke_l0": woke_l0,
                "fallback_to_l0": fallback_to_l0,
                "spooled_count": spooled_count,
                "pushed_count": pushed_count,
            }
        )

    # 3. NORMAL priority DONE (and any other NORMAL kind): route to envelope.to,
    #    auto-walking parent_cid past retired/archived ancestors, falling back to @l0 if unresolved.
    if env.priority == EnvelopePriority.NORMAL:
        recipients = resolve_address(
            env.to,
            sender_cid=env.sender_cid,
            ops_dir=resolved_ops_dir,
            shifts_dirs=shifts_dirs,
        )
        recipients, _walked = _walk_to_live_ancestors(
            recipients,
            ops_dir=resolved_ops_dir,
            shifts_dirs=shifts_dirs,
        )
        fallback_spool_key = env.to
        if not recipients and env.to.strip().lower() != "@l0":
            recipients = resolve_address(
                "@l0",
                sender_cid=env.sender_cid,
                ops_dir=resolved_ops_dir,
                shifts_dirs=shifts_dirs,
            )
            fallback_to_l0 = True
            fallback_spool_key = "@l0"

        deliveries, pushed_count, spooled_count, woke_l0 = _deliver_to_recipients(
            env,
            recipients,
            fallback_spool_key=fallback_spool_key,
            ops_dir=resolved_ops_dir,
            transport=active_transport,
            shifts_dirs=shifts_dirs,
        )
        delivery_state = _compute_delivery_state(deliveries, pushed_count, spooled_count)
        return _finish(
            {
                "ok": True,
                "envelope_id": env.envelope_id,
                "idempotency_key": env.idempotency_key,
                "kind": env.kind.value,
                "priority": env.priority.value,
                "to": env.to,
                "delivery_state": delivery_state,
                "delivery_receipt": _summarize_delivery_receipt(deliveries, env.to),
                "deliveries": deliveries,
                "woke_l0": woke_l0,
                "fallback_to_l0": fallback_to_l0,
                "spooled_count": spooled_count,
                "pushed_count": pushed_count,
            }
        )

    # 4. URGENT priority: immediate dispatch to ALL resolved recipients,
    #    auto-walking parent_cid past retired/archived ancestors, spooling on
    #    any transient failure or unresolved logical role.
    recipients = resolve_address(
        env.to,
        sender_cid=env.sender_cid,
        ops_dir=resolved_ops_dir,
        shifts_dirs=shifts_dirs,
    )
    recipients, _walked = _walk_to_live_ancestors(
        recipients,
        ops_dir=resolved_ops_dir,
        shifts_dirs=shifts_dirs,
    )
    deliveries, pushed_count, spooled_count, woke_l0 = _deliver_to_recipients(
        env,
        recipients,
        fallback_spool_key=env.to,
        ops_dir=resolved_ops_dir,
        transport=active_transport,
        shifts_dirs=shifts_dirs,
    )
    delivery_state = _compute_delivery_state(deliveries, pushed_count, spooled_count)
    return _finish(
        {
            "ok": True,
            "envelope_id": env.envelope_id,
            "idempotency_key": env.idempotency_key,
            "kind": env.kind.value,
            "priority": env.priority.value,
            "to": env.to,
            "delivery_state": delivery_state,
            "delivery_receipt": _summarize_delivery_receipt(deliveries, env.to),
            "deliveries": deliveries,
            "woke_l0": woke_l0,
            "fallback_to_l0": False,
            "spooled_count": spooled_count,
            "pushed_count": pushed_count,
        }
    )


def send_comms_message(
    to: str,
    kind: str | EnvelopeKind,
    *,
    message: str = "",
    payload: dict[str, Any] | None = None,
    priority: str | EnvelopePriority | None = None,
    sender_cid: str = "",
    sender_role: str = "",
    sender_slot: str = "",
    correlation_id: str = "",
    idempotency_key: str = "",
    ttl_s: int | None = None,
    ops_dir: str | Path | None = None,
    transport: Callable[[str, str, CommsEnvelopeV1], dict[str, Any]] | None = None,
    wave_complete: bool = False,
    milestone_batch_size: int = DEFAULT_MILESTONE_BATCH_SIZE,
    shifts_dirs: list[Path] | None = None,
) -> dict[str, Any]:
    """Construct a CommsEnvelopeV1 and route it via route_envelope."""
    _validate_positive_int("milestone_batch_size", milestone_batch_size)
    if ttl_s is not None:
        _validate_positive_int("ttl_s", ttl_s)
    envelope = make_envelope(
        to=to,
        kind=kind,
        priority=priority,
        message=message,
        payload=payload if payload is not None else {},
        sender_cid=sender_cid,
        sender_role=sender_role,
        sender_slot=sender_slot,
        correlation_id=correlation_id,
        idempotency_key=idempotency_key,
        ttl_s=ttl_s,
    )
    return route_envelope(
        envelope,
        ops_dir=ops_dir,
        transport=transport,
        wave_complete=wave_complete,
        milestone_batch_size=milestone_batch_size,
        shifts_dirs=shifts_dirs,
    )
