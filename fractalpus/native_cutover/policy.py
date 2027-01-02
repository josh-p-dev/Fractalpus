"""Single source of truth (SSOT) for native Blood dispatch policy.

Pure Python 3.10+ standard library only; zero heavy imports so ultra-fast
hot-path callers (e.g., ``cli_native_portal.py`` and isolated ``python -I -B``
subprocesses) can load this module directly without pulling in manager or
manifest graphs.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

EXIT_NOT_YET_LINKED: int = 78
NATIVE_BIN_ENV: str = "FRACTALPUS_NATIVE_BIN"
NATIVE_DISABLE_ENV: str = "FRACTALPUS_DISABLE_NATIVE_BLOOD"
NATIVE_FIRST_ENV: str = "FRACTALPUS_NATIVE_FIRST"
DEFAULT_OPT_OUT_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})
DEFAULT_OPT_OUT_FALSY: frozenset[str] = frozenset({"0", "false", "no", "off"})
DEFAULT_ON_CUTOVER_TARGETS: frozenset[str] = frozenset({"bus", "autopilot", "hooks"})
STDERR_TAIL_LIMIT: int = 512

_REDACTED_SECRET = "[REDACTED_SECRET]"
_REDACTED_PATH = "[REDACTED_PATH]"
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(Bearer|Basic|Token)\s+[A-Za-z0-9._~+/=-]{6,}"
)
_URL_CREDS_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9+.-]{0,31}://)([^/\s:@]+):([^/\s@]+)@"
)
_KNOWN_TOKEN_RE = re.compile(
    r"\b(?:"
    r"sk-(?:or-v1-|proj-|live-|test-)?[A-Za-z0-9._-]{8,}"
    r"|pk_(?:live|test)_[A-Za-z0-9]{8,}"
    r"|rk_(?:live|test)_[A-Za-z0-9]{8,}"
    r"|gh[pousr]_[A-Za-z0-9_]{8,}"
    r"|github_pat_[A-Za-z0-9_]{8,}"
    r"|AIza[0-9A-Za-z_-]{16,}"
    r"|xox[baprs]-[0-9A-Za-z-]{8,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|ASIA[0-9A-Z]{16}"
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r")\b"
)
_SECRET_KEY_NAMES = (
    r"api[_-]?key|secret|password|passwd|pwd|access[_-]?token|refresh[_-]?token"
    r"|auth[_-]?token|client[_-]?secret|private[_-]?key|token|authorization"
    r"|set-cookie|cookie"
)
_KV_SECRET_RE = re.compile(
    r"(?i)(?:([\"'])(" + _SECRET_KEY_NAMES + r")\1|\b(" + _SECRET_KEY_NAMES + r"))"
    r"(\s*[:=]\s*)"
    r"(?:\"([^\"]*)\"|'([^']*)'|([^\s\"',;}]+))"
)
_WINDOWS_DRIVE_PATH_RE = re.compile(r"\b[A-Za-z]:[\\/][^\s\"'`<>|;,]+")
_POSIX_HOME_PATH_RE = re.compile(
    r"(?:/Users/|/home/|/private/var/folders/)[^\s\"'`<>|;,]+"
)
_LAUNCH_ROUTE_HINT_KEYS: frozenset[str] = frozenset(
    {
        "slot",
        "level",
        "coupled",
        "disjoint",
        "owned_globs",
        "fast_spawn_eligible",
    }
)
# Canonical EnvelopeKind values from fractalpus-native/bus_comms/envelope.blood.
_VALID_COMMS_KINDS: frozenset[str] = frozenset(
    {
        "BLOCKED",
        "GLOB_REQUEST",
        "CONTRACT_CHANGE",
        "PR_READY",
        "MERGED",
        "DONE",
        "HANDOFF",
        "HEARTBEAT_ALERT",
        "PROGRESS",
        "DIGEST",
    }
)


def _normalize_enum_token(raw: str) -> str:
    return raw.strip().upper().replace("-", "_").replace(" ", "_")


def _replace_kv_secret(match: re.Match[str]) -> str:
    key_quote, quoted_key, bare_key, sep, dq_val, sq_val, _bare_val = match.groups()
    key_part = f"{key_quote}{quoted_key}{key_quote}" if quoted_key is not None else str(bare_key)
    if dq_val is not None:
        return f'{key_part}{sep}"{_REDACTED_SECRET}"'
    if sq_val is not None:
        return f"{key_part}{sep}'{_REDACTED_SECRET}'"
    return f"{key_part}{sep}{_REDACTED_SECRET}"


@dataclass(frozen=True)
class NativeGateDecision:
    """Decision returned by :func:`evaluate_native_dispatch_gate`."""

    allow_native: bool
    reason: str
    tampered: bool = False


@dataclass(frozen=True)
class NativeProcessOutcome:
    """Classification returned by :func:`classify_native_process_outcome`."""

    used_native: bool
    should_fallback: bool
    reason: str
    record_cb_failure: bool = False
    trip_breaker: bool = False
    stderr_tail: str = ""


def redact_bucket_a_stderr(
    text: str | bytes | None,
    *,
    max_chars: int = STDERR_TAIL_LIMIT,
) -> str:
    """Return a bounded, Bucket-A-redacted tail of native ``stderr``.

    Scrubs auth headers, URL credentials, API/bearer tokens, key-value secrets,
    and machine-local Windows/POSIX home paths BEFORE truncating to ``max_chars``
    so partial secret prefixes or suffixes can never leak into telemetry.
    """
    if text is None:
        return ""
    if isinstance(text, bytes):
        raw = text.decode("utf-8", errors="replace")
    else:
        raw = str(text)
    cleaned = raw.strip()
    if not cleaned:
        return ""

    redacted = cleaned
    if "://" in redacted:
        redacted = _URL_CREDS_RE.sub(rf"\1{_REDACTED_SECRET}@", redacted)
    if " " in redacted or "\t" in redacted:
        redacted = _AUTH_HEADER_RE.sub(rf"\1 {_REDACTED_SECRET}", redacted)
    redacted = _KNOWN_TOKEN_RE.sub(_REDACTED_SECRET, redacted)
    if ":" in redacted or "=" in redacted:
        redacted = _KV_SECRET_RE.sub(_replace_kv_secret, redacted)
    if ":" in redacted:
        redacted = _WINDOWS_DRIVE_PATH_RE.sub(_REDACTED_PATH, redacted)
    if (
        "/Users/" in redacted
        or "/home/" in redacted
        or "/private/var/folders/" in redacted
    ):
        redacted = _POSIX_HOME_PATH_RE.sub(_REDACTED_PATH, redacted)

    if max_chars <= 0 or len(redacted) <= max_chars:
        return redacted
    dropped = len(redacted) - max_chars
    return f"...[truncated {dropped} chars]\n{redacted[-max_chars:]}"


def compute_binary_sha256_safe(binary_path: str | Path | None) -> str:
    """Compute lowercase SHA-256 hex digest for ``binary_path``, or ``''`` if unavailable."""
    if not binary_path:
        return ""
    try:
        path = Path(binary_path)
        if not path.is_file():
            return ""
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def normalize_bus_route_stdin_payload(
    domain: str,
    subcommand_argv: Sequence[str],
    stdin_bytes: bytes | None,
) -> bytes | None:
    """Normalize launch/``l0`` routing payloads into valid ``CommsEnvelopeV1`` JSON.

    ``fractalpus-native bus-comms route`` invokes ``route_envelope_json``, which
    requires ``CommsEnvelopeV1`` fields (``to`` and valid ``kind``) and exits 1
    with ``route failed`` on raw launch-routing JSON dicts.
    """
    if stdin_bytes is None:
        return None
    norm_domain = str(domain or "").strip().lower().replace("_", "-")
    if norm_domain != "bus-comms":
        return stdin_bytes

    tokens = [str(tok).strip().lower() for tok in subcommand_argv if str(tok).strip()]
    while tokens and tokens[0] in ("bus-comms", "bus_comms", "bus"):
        tokens = tokens[1:]
    if not tokens or tokens[0] != "route":
        return stdin_bytes

    try:
        raw_text = stdin_bytes.decode("utf-8")
        data = json.loads(raw_text)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return stdin_bytes

    if not isinstance(data, dict):
        return stdin_bytes

    raw_to = data.get("to")
    raw_kind = data.get("kind")
    # Preserve explicit valid CommsEnvelopeV1 messages byte-for-byte across all
    # canonical kinds and channel/role addresses (e.g., #pr-ready, @cos, @l0).
    if isinstance(raw_kind, str) and raw_kind.strip():
        return stdin_bytes
    if isinstance(raw_to, str) and raw_to.strip().startswith(("@", "#")):
        return stdin_bytes

    if not any(k in data for k in _LAUNCH_ROUTE_HINT_KEYS):
        return stdin_bytes

    recipient_raw = (
        str(
            data.get("to")
            or data.get("recipient")
            or data.get("target")
            or data.get("level")
            or "l0"
        )
        .strip()
        .lower()
    )
    if not recipient_raw:
        recipient_raw = "l0"
    to_addr = (
        recipient_raw if recipient_raw.startswith(("@", "#")) else f"@{recipient_raw}"
    )

    kind = "PROGRESS"
    priority = str(data.get("priority") or "NORMAL").strip().upper() or "NORMAL"
    message = str(
        data.get("message")
        or data.get("body")
        or f"launch route {data.get('slot') or recipient_raw}"
    ).strip()

    existing_payload = data.get("payload")
    payload: dict[str, object] = (
        dict(existing_payload) if isinstance(existing_payload, dict) else {}
    )
    for key, val in data.items():
        if key not in (
            "to",
            "kind",
            "priority",
            "message",
            "payload",
            "schema_version",
            "sender_cid",
            "sender_role",
            "sender_slot",
            "envelope_id",
            "timestamp_utc",
            "idempotency_key",
            "correlation_id",
            "ttl_s",
        ):
            payload.setdefault(key, val)

    envelope: dict[str, object] = {
        "to": to_addr,
        "kind": kind,
        "priority": priority,
        "message": message,
        "payload": payload,
        "schema_version": str(data.get("schema_version") or "1.0"),
    }
    for meta_key in (
        "sender_cid",
        "sender_role",
        "sender_slot",
        "envelope_id",
        "timestamp_utc",
        "idempotency_key",
        "correlation_id",
        "ttl_s",
    ):
        if meta_key in data and data[meta_key] is not None:
            envelope[meta_key] = data[meta_key]

    return json.dumps(envelope, separators=(",", ":")).encode("utf-8")


def is_native_blood_disabled(
    env: Mapping[str, str] | None = None,
    *,
    disable_native: bool = False,
) -> bool:
    """Return ``True`` when native Blood dispatch is explicitly disabled."""
    if disable_native:
        return True
    env_map = os.environ if env is None else env
    raw = env_map.get(NATIVE_DISABLE_ENV, "")
    return isinstance(raw, str) and raw.strip().lower() in DEFAULT_OPT_OUT_TRUTHY


def is_native_first_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return ``True`` when native-first routing is enabled (default-ON unless opted out)."""
    if is_native_blood_disabled(env=env):
        return False
    env_map = os.environ if env is None else env
    raw = env_map.get(NATIVE_FIRST_ENV, "")
    return not (isinstance(raw, str) and raw.strip().lower() in DEFAULT_OPT_OUT_FALSY)


def is_native_target_default_on(
    target: str,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return ``True`` when a Pure-Blood S0 cutover target defaults to native-first."""
    if not is_native_first_enabled(env=env):
        return False
    norm = str(target).strip().lower().replace("-", "_")
    if norm == "bus_comms":
        norm = "bus"
    return norm in DEFAULT_ON_CUTOVER_TARGETS


def evaluate_native_dispatch_gate(
    *,
    verified: bool,
    has_binary: bool,
    tampered: bool = False,
    disabled: bool = False,
    verification_reason: str = "",
) -> NativeGateDecision:
    """Evaluate fail-closed eligibility to execute a native Blood binary."""
    if disabled:
        return NativeGateDecision(
            allow_native=False,
            reason="native_disabled",
            tampered=False,
        )
    if tampered:
        return NativeGateDecision(
            allow_native=False,
            reason=verification_reason or "sha256_mismatch",
            tampered=True,
        )
    if not has_binary:
        return NativeGateDecision(
            allow_native=False,
            reason=verification_reason or "binary_missing",
            tampered=False,
        )
    if not verified:
        return NativeGateDecision(
            allow_native=False,
            reason=verification_reason or "binary_unverified",
            tampered=False,
        )
    return NativeGateDecision(
        allow_native=True,
        reason=verification_reason or "verified",
        tampered=False,
    )


def classify_native_process_outcome(
    *,
    returncode: int | None,
    timed_out: bool = False,
    os_error: str | None = None,
    fallback_on_nonzero: bool = True,
    stderr: str | bytes | None = None,
) -> NativeProcessOutcome:
    """Classify the outcome of spawning a verified native Blood process."""
    if timed_out:
        return NativeProcessOutcome(
            used_native=False,
            should_fallback=True,
            reason="native_timeout",
            record_cb_failure=True,
            trip_breaker=False,
            stderr_tail=redact_bucket_a_stderr(stderr),
        )
    if os_error is not None:
        return NativeProcessOutcome(
            used_native=False,
            should_fallback=True,
            reason=f"native_os_error:{os_error}" if os_error else "native_os_error",
            record_cb_failure=True,
            trip_breaker=False,
            stderr_tail=redact_bucket_a_stderr(stderr),
        )
    if returncode is None:
        return NativeProcessOutcome(
            used_native=False,
            should_fallback=True,
            reason="native_no_exit_code",
            record_cb_failure=True,
            trip_breaker=False,
            stderr_tail=redact_bucket_a_stderr(stderr),
        )
    if returncode == EXIT_NOT_YET_LINKED:
        return NativeProcessOutcome(
            used_native=False,
            should_fallback=True,
            reason="native_not_yet_linked",
            record_cb_failure=False,
            trip_breaker=False,
            stderr_tail=redact_bucket_a_stderr(stderr),
        )
    if returncode == 0:
        return NativeProcessOutcome(
            used_native=True,
            should_fallback=False,
            reason="ok",
            record_cb_failure=False,
            trip_breaker=False,
            stderr_tail="",
        )
    safe_stderr_tail = redact_bucket_a_stderr(stderr)
    if fallback_on_nonzero:
        return NativeProcessOutcome(
            used_native=False,
            should_fallback=True,
            reason=f"native_nonzero_exit:{returncode}",
            record_cb_failure=True,
            trip_breaker=False,
            stderr_tail=safe_stderr_tail,
        )
    return NativeProcessOutcome(
        used_native=False,
        should_fallback=False,
        reason=f"native_exit_{returncode}",
        record_cb_failure=True,
        trip_breaker=False,
        stderr_tail=safe_stderr_tail,
    )


def classify_native_dispatch_effect(
    *,
    used_native: bool,
    verdict_verified_parity: bool,
    reason: str = "ok",
) -> tuple[str, bool]:
    """Return ``(action, effective)`` honoring parity verification honestly.

    Only returns ``("dispatch_native_verified", True)`` when BOTH
    ``used_native`` is ``True`` AND ``verdict_verified_parity`` is ``True``.
    """
    _ = reason
    if used_native is True:
        if verdict_verified_parity is True:
            return ("dispatch_native_verified", True)
        return ("dispatch_native_unverified", False)
    return ("dispatch_fallback", False)


__all__ = (
    "DEFAULT_ON_CUTOVER_TARGETS",
    "DEFAULT_OPT_OUT_FALSY",
    "DEFAULT_OPT_OUT_TRUTHY",
    "EXIT_NOT_YET_LINKED",
    "NATIVE_BIN_ENV",
    "NATIVE_DISABLE_ENV",
    "NATIVE_FIRST_ENV",
    "STDERR_TAIL_LIMIT",
    "NativeGateDecision",
    "NativeProcessOutcome",
    "classify_native_dispatch_effect",
    "classify_native_process_outcome",
    "compute_binary_sha256_safe",
    "evaluate_native_dispatch_gate",
    "is_native_blood_disabled",
    "is_native_first_enabled",
    "is_native_target_default_on",
    "normalize_bus_route_stdin_payload",
    "redact_bucket_a_stderr",
)
