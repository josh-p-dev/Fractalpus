"""Deterministic verifier for board GraphQL fetch retry and 429/Retry-After backpressure."""

from __future__ import annotations

import datetime
import email.utils
import math
import re
from collections.abc import Iterable, Mapping
from typing import Any

_INVENTED_CAP_KEY_RE = re.compile(
    r"^(?:hard_cap_[a-z0-9_]+|max_workers|max_tabs|clamp_[a-z0-9_]*concurrency)$",
    re.IGNORECASE,
)

_RATE_LIMIT_PHRASES = (
    "rate limit",
    "secondary rate limit",
    "too many requests",
    "abuse detection",
)


def _utc_now(now: datetime.datetime | None = None) -> datetime.datetime:
    if now is None:
        return datetime.datetime.now(datetime.timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=datetime.timezone.utc)
    return now.astimezone(datetime.timezone.utc)


def _parse_event_timestamp(raw: Any) -> datetime.datetime | None:
    if isinstance(raw, datetime.datetime):
        return _utc_now(raw)
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            parsed = datetime.datetime.fromisoformat(text)
        except ValueError:
            return None
        return _utc_now(parsed)
    return None


def parse_retry_after(
    value: Any,
    *,
    now: datetime.datetime | None = None,
) -> float | None:
    """Parse a ``Retry-After`` value (delta-seconds or HTTP-date) into delay seconds.

    Returns ``None`` when ``value`` is missing/blank or cannot be parsed.
    HTTP-date timestamps are normalized to ``datetime.timezone.utc`` and clamped
    to ``>= 0.0`` relative to ``now`` (or current UTC time).
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        numeric = float(value)
        if not math.isfinite(numeric):
            return None
        return max(0.0, numeric)
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None

    try:
        numeric = float(text)
    except ValueError:
        numeric = math.nan
    if math.isfinite(numeric):
        return max(0.0, numeric)

    try:
        dt = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    target_utc = _utc_now(dt)
    ref_utc = _utc_now(now)
    return max(0.0, (target_utc - ref_utc).total_seconds())


def check_policy_invented_caps(
    policy: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Return violations for any hardcoded/invented concurrency cap keys in ``policy``."""
    if not policy:
        return []
    violations: list[dict[str, Any]] = []
    for key, val in policy.items():
        key_str = str(key)
        if _INVENTED_CAP_KEY_RE.match(key_str):
            violations.append(
                {
                    "code": "INVENTED_CAP",
                    "key": key_str,
                    "value": val,
                    "message": (
                        f"Policy key {key_str!r} specifies an invented concurrency cap; "
                        "govern concurrency via real RAM/CPU/429/Retry-After backpressure."
                    ),
                }
            )
    return violations


def _is_rate_limit_event(event: Mapping[str, Any]) -> bool:
    if event.get("rate_limited") is True:
        return True
    status = event.get("status_code", event.get("status"))
    if status == 429:
        return True
    error_text = str(event.get("error") or event.get("message") or "").lower()
    return any(phrase in error_text for phrase in _RATE_LIMIT_PHRASES)


def _extract_observed_delay(event: Mapping[str, Any]) -> float | None:
    for field in ("observed_delay", "delay_seconds", "sleep_seconds"):
        if field in event and event[field] is not None:
            raw = event[field]
            if isinstance(raw, bool):
                return None
            try:
                val = float(raw)
            except (TypeError, ValueError):
                return None
            return val if math.isfinite(val) else None
    return None


def verify_graphql_fetch_backpressure(
    events: Iterable[Mapping[str, Any]],
    *,
    policy: Mapping[str, Any] | None = None,
    jitter_tolerance: float = 0.05,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Verify retry/backpressure compliance across GraphQL fetch trace events."""
    checked_at = _utc_now(now).isoformat()
    tolerance = max(0.0, float(jitter_tolerance))
    violations: list[dict[str, Any]] = check_policy_invented_caps(policy)

    events_checked = 0
    rate_limit_events = 0
    prev_backoff_delay: float | None = None

    for idx, event in enumerate(events):
        events_checked += 1
        if not _is_rate_limit_event(event):
            continue
        rate_limit_events += 1

        observed_delay = _extract_observed_delay(event)
        event_now = _parse_event_timestamp(event.get("timestamp") or event.get("at")) or _utc_now(now)
        raw_retry_after = event.get("retry_after")
        if raw_retry_after is None and isinstance(event.get("headers"), Mapping):
            headers = event["headers"]
            raw_retry_after = headers.get("Retry-After") or headers.get("retry-after")
        required_delay = parse_retry_after(raw_retry_after, now=event_now)

        if observed_delay is None or observed_delay <= 0.0:
            violations.append(
                {
                    "code": "HOT_RETRY_LOOP",
                    "event_index": idx,
                    "observed_delay": observed_delay,
                    "required_delay": required_delay,
                    "message": (
                        f"Rate-limit event {idx} retried with zero/missing delay "
                        f"({observed_delay!r}s)."
                    ),
                }
            )
            continue

        if required_delay is not None:
            if observed_delay + tolerance < required_delay:
                violations.append(
                    {
                        "code": "RETRY_AFTER_VIOLATION",
                        "event_index": idx,
                        "observed_delay": observed_delay,
                        "required_delay": required_delay,
                        "jitter_tolerance": tolerance,
                        "message": (
                            f"Rate-limit event {idx} waited {observed_delay:.3f}s, "
                            f"shorter than Retry-After={required_delay:.3f}s "
                            f"(tolerance={tolerance:.3f}s)."
                        ),
                    }
                )
        else:
            if prev_backoff_delay is not None and observed_delay + tolerance < prev_backoff_delay:
                violations.append(
                    {
                        "code": "BACKOFF_REGRESSION",
                        "event_index": idx,
                        "observed_delay": observed_delay,
                        "previous_delay": prev_backoff_delay,
                        "jitter_tolerance": tolerance,
                        "message": (
                            f"Rate-limit event {idx} backoff regressed from "
                            f"{prev_backoff_delay:.3f}s to {observed_delay:.3f}s."
                        ),
                    }
                )
            prev_backoff_delay = observed_delay

    return {
        "ok": len(violations) == 0,
        "violations": violations,
        "events_checked": events_checked,
        "rate_limit_events": rate_limit_events,
        "checked_at": checked_at,
    }


__all__ = [
    "check_policy_invented_caps",
    "parse_retry_after",
    "verify_graphql_fetch_backpressure",
]
