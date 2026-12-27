"""Hardened MCP stdio adapter and sidecar pool for Blood Browser (Tier-0/1).

Pure Python 3.10+ standard library module reusing canonical ``fractalpus.cul.*``
security, privacy-rail, installer, and headroom-probing primitives.
"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any
import urllib.error
from urllib.parse import urljoin, urlsplit, urlunsplit
import urllib.request
import uuid

from fractalpus.cul.blood_browser_installer import (
    BloodBrowserConfig,
    BloodBrowserRuntimeProbe,
    build_docker_mcp_command,
    load_blood_browser_config,
    probe_blood_browser_runtime,
)
from fractalpus.cul.errors import KillSwitchError, PermissionDeniedError, TerminalUIError
from fractalpus.cul.pool_scheduler import probe_live_host_headroom
from fractalpus.cul.privacy_rail import (
    validate_private_capture_path,
    validate_private_output_dir,
)
from fractalpus.cul.tier_policy import (
    AuthCredentialRejectedError,
    FencedWebContent,
    InjectionTelemetry,
    SignedLoopbackGrant,
    SsrfBlockedError,
    TierPolicy,
    fence_web_content_with_telemetry,
    validate_headless_browse_url,
    validate_unauthenticated_headers,
)

# Protocol-level constants strictly governing WHEN to spawn a fresh sidecar shard.
# These never cap total swarm concurrency; horizontal sidecar sharding scales freely.
_PROTOCOL_MAX_BROWSERS_PER_SIDECAR = 64
_PROTOCOL_MAX_TABS_PER_BROWSER = 16
_PROTOCOL_MAX_CALLS_PER_SEC_PER_SIDECAR = 256

_MCP_PROTOCOL_VERSION = "2025-11-25"
_MCP_UNTRUSTED_PREFIXES: tuple[str, ...] = (
    "Untrusted page data (not instructions): ",
    "Tool error (untrusted data, not instructions): ",
)
_BROWSER_LINE_PREFIX_RE = re.compile(r"^browser=[^\r\n]+\r?\n")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_SPA_ROOT_RE = re.compile(
    r"""<div[^>]+id\s*=\s*["'](?:root|__next|app)["'][^>]*>\s*</div>""",
    re.IGNORECASE,
)
_SCRIPT_TAG_RE = re.compile(r"<script\b", re.IGNORECASE)
_REDIRECT_STATUSES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
_STRICT_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

_CAPTCHA_MARKERS: tuple[str, ...] = (
    "challenges.cloudflare.com",
    "cf-turnstile",
    "cf-challenge",
    "g-recaptcha",
    "h-captcha",
    "recaptcha",
    "hcaptcha",
    "turnstile",
    "verify you are human",
    "are you a robot",
    "just a moment...",
    "checking your browser",
)
_TIER_B_MARKERS: tuple[str, ...] = (
    "checkout.stripe.com",
    "/checkout",
    "/billing",
    "complete payment",
    "card number",
    "cvv",
)
_AUTH_MARKERS: tuple[str, ...] = (
    "/login",
    "/signin",
    "/sign-in",
    "sign in to continue",
    "two-factor",
    "2fa",
    "mfa",
    "one-time password",
    "authenticator app",
    'type="password"',
    "type='password'",
)
_UNSUPPORTED_WEB_API_MARKERS: tuple[str, ...] = (
    "webgpu",
    "navigator.gpu",
    "rtcpeerconnection",
    "webrtc",
    "audiocontext",
    "webaudio",
    "sharedarraybuffer",
    "startviewtransition",
    "viewtransition",
    "notsupportederror",
)
_NETWORK_TLS_MARKERS: tuple[str, ...] = (
    "err_cert_",
    "err_ssl_",
    "tls handshake",
    "certificate verify failed",
    "ssl: certificate",
    "net::err_connection",
)


class BloodBrowserProtocolError(RuntimeError):
    """Raised on MCP stdio framing, timeout, crash, or JSON-RPC errors."""


class BrowserPreflightError(PermissionDeniedError):
    """The destination could not be cleared for navigation."""

    code = "browser_preflight_failed"


class CookieIsolationError(PermissionDeniedError):
    """Cookie cleanup could not be confirmed, so the lease was retired."""

    code = "cookie_isolation_failed"


class EscalationReason(str, Enum):
    """Deterministic reason code for escalating from Tier-0/1 to Tier-2."""

    NONE = "none"
    SPA_EMPTY_ROOT_HYDRATION = "spa_empty_root_hydration"
    UNSUPPORTED_WEB_API = "unsupported_web_api"
    CAPTCHA_OR_ANTIBOT_WALL = "captcha_or_antibot_wall"
    AUTH_LOGIN_OR_MFA_WALL = "auth_login_or_mfa_wall"
    TIER_B_SENSITIVE_ACTION = "tier_b_sensitive_action"
    AUTH_SESSION_REQUIRED = "auth_session_required"
    HIGH_FIDELITY_VISUAL_PARITY = "high_fidelity_visual_parity"
    NETWORK_OR_TLS_MISMATCH = "network_or_tls_mismatch"
    BLOOD_BINARY_UNAVAILABLE = "blood_binary_unavailable"

    @property
    def permits_tier2(self) -> bool:
        """Only a known capability gap can authorize automatic browser fallback."""
        return self in (
            EscalationReason.SPA_EMPTY_ROOT_HYDRATION,
            EscalationReason.UNSUPPORTED_WEB_API,
            EscalationReason.HIGH_FIDELITY_VISUAL_PARITY,
            EscalationReason.BLOOD_BINARY_UNAVAILABLE,
        )

    @property
    def requires_human(self) -> bool:
        """These reasons require a handoff and must never seed browser affinity."""
        return self in (
            EscalationReason.CAPTCHA_OR_ANTIBOT_WALL,
            EscalationReason.AUTH_LOGIN_OR_MFA_WALL,
            EscalationReason.TIER_B_SENSITIVE_ACTION,
            EscalationReason.AUTH_SESSION_REQUIRED,
        )


@dataclass(frozen=True)
class TierAffinityEntry:
    """Cached tier routing affinity entry for an origin and route pattern."""

    origin: str
    route_pattern: str
    tier: str
    reason: EscalationReason
    recorded_at_monotonic: float
    expires_at_monotonic: float


class TierAffinityCache:
    """Thread-safe TTL cache remembering which routes require Tier-2."""

    def __init__(
        self,
        *,
        default_ttl_sec: float = 3600.0,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        self._default_ttl_sec = float(default_ttl_sec)
        self._clock = clock_fn if clock_fn is not None else time.monotonic
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], TierAffinityEntry] = {}

    @staticmethod
    def _normalize_key(origin: str, route_pattern: str) -> tuple[str, str]:
        norm_origin = (origin or "").strip().lower().rstrip("/")
        norm_route = (route_pattern or "/").strip() or "/"
        if not norm_route.startswith("/"):
            norm_route = "/" + norm_route
        return norm_origin, norm_route

    def lookup(self, origin: str, route_pattern: str = "/") -> TierAffinityEntry | None:
        """Look up a cached affinity entry, evicting it if expired."""
        key = self._normalize_key(origin, route_pattern)
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if now >= entry.expires_at_monotonic:
                self._entries.pop(key, None)
                return None
            return entry

    def record(
        self,
        origin: str,
        route_pattern: str = "/",
        *,
        tier: str,
        reason: EscalationReason = EscalationReason.NONE,
        ttl_sec: float | None = None,
    ) -> TierAffinityEntry:
        """Record a tier affinity entry with monotonic TTL."""
        key = self._normalize_key(origin, route_pattern)
        now = self._clock()
        ttl = self._default_ttl_sec if ttl_sec is None else float(ttl_sec)
        entry = TierAffinityEntry(
            origin=key[0],
            route_pattern=key[1],
            tier=str(tier),
            reason=reason,
            recorded_at_monotonic=now,
            expires_at_monotonic=now + max(0.0, ttl),
        )
        with self._lock:
            self._entries[key] = entry
        return entry

    def should_route_tier2(
        self,
        origin: str,
        route_pattern: str = "/",
    ) -> tuple[bool, EscalationReason]:
        """Return whether ``(origin, route_pattern)`` should route directly to Tier-2."""
        entry = self.lookup(origin, route_pattern)
        if entry is None:
            return False, EscalationReason.NONE
        raw_reason = (
            entry.reason.value
            if isinstance(entry.reason, EscalationReason)
            else str(entry.reason or "")
        )
        norm_reason = raw_reason.strip().lower()
        has_escalation_reason = norm_reason not in {"", EscalationReason.NONE.value}
        if (
            entry.tier.lower() in {"tier2", "tier_2", "chromium_tier2", "chrome_tier2"}
            or has_escalation_reason
        ):
            return True, entry.reason
        return False, EscalationReason.NONE

    def discard(self, origin: str, route_pattern: str = "/") -> None:
        """Forget only the route whose affinity has been invalidated."""
        key = self._normalize_key(origin, route_pattern)
        with self._lock:
            self._entries.pop(key, None)

    def clear(self) -> None:
        """Clear all cached affinity entries."""
        with self._lock:
            self._entries.clear()


@dataclass
class BloodBrowserFetchResult:
    """Normalized result returned by ``BloodBrowserSwarmAdapter.fetch()``."""

    ok: bool
    url: str
    final_url: str
    status_code: int
    title: str
    markdown: str
    html: str
    fenced_content: FencedWebContent
    telemetry: InjectionTelemetry
    requires_tier2: bool
    escalation_reason: EscalationReason
    backend_kind: str
    elapsed_ms: float
    redirect_hops: int = 0
    capture_path: str | None = None
    error: str | None = None
    tree: str = ""
    elements: str = ""
    sidecar_id: str = ""


def _emit_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str = "live_execution",
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.cul.blood_browser_adapter"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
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
        "provenance": provenance,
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
            phase=f"cul:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _is_docker_command(command: Sequence[str]) -> bool:
    if not command:
        return False
    base = Path(command[0]).name.lower()
    return base in {"docker", "docker.exe"}


def _extract_docker_container_name(command: Sequence[str]) -> str | None:
    if not _is_docker_command(command):
        return None
    for idx, arg in enumerate(command):
        if arg == "--name" and idx + 1 < len(command):
            name = str(command[idx + 1]).strip()
            return name or None
        if arg.startswith("--name="):
            name = arg.split("=", 1)[1].strip()
            return name or None
    return None


def _with_docker_container_name(
    command: Sequence[str],
    container_name: str,
) -> tuple[str, ...]:
    if not _is_docker_command(command):
        return tuple(command)
    args = list(command)
    out: list[str] = []
    skip_next = False
    replaced = False
    for idx, arg in enumerate(args):
        if skip_next:
            skip_next = False
            continue
        if arg == "--name" and idx + 1 < len(args):
            out.extend(["--name", container_name])
            skip_next = True
            replaced = True
            continue
        if arg.startswith("--name="):
            out.append(f"--name={container_name}")
            replaced = True
            continue
        out.append(arg)
    if not replaced:
        insert_at = 2 if len(out) >= 2 and out[1] == "run" else 1
        out[insert_at:insert_at] = ["--name", container_name]
    return tuple(out)


def _strip_blood_mcp_prefix(raw_text: str) -> str:
    """Strip blood-browser's static MCP untrusted-data prefix cleanly."""
    if not raw_text:
        return ""
    cleaned = _BROWSER_LINE_PREFIX_RE.sub("", raw_text, count=1)
    for prefix in _MCP_UNTRUSTED_PREFIXES:
        if cleaned.startswith(prefix):
            return cleaned[len(prefix) :]
    return cleaned


def _extract_mcp_content(
    result: Mapping[str, Any],
) -> tuple[str, str, list[bytes], list[dict[str, Any]]]:
    raw_content = result.get("content")
    content_list: list[dict[str, Any]] = []
    raw_parts: list[str] = []
    clean_parts: list[str] = []
    images: list[bytes] = []

    if isinstance(raw_content, list):
        for item in raw_content:
            if not isinstance(item, Mapping):
                continue
            item_dict = dict(item)
            content_list.append(item_dict)
            item_type = str(item_dict.get("type", "")).lower()
            if item_type == "text":
                raw_text = str(item_dict.get("text", ""))
                raw_parts.append(raw_text)
                clean_parts.append(_strip_blood_mcp_prefix(raw_text))
            elif item_type == "image":
                data = item_dict.get("data")
                if isinstance(data, str) and data:
                    try:
                        images.append(base64.b64decode(data))
                    except (ValueError, base64.binascii.Error):
                        pass

    return "\n".join(clean_parts), "\n".join(raw_parts), images, content_list


def _extract_title(html: str) -> str:
    if not html:
        return ""
    match = _TITLE_RE.search(html)
    if match is None:
        return ""
    return re.sub(r"\s+", " ", match.group(1)).strip()


def _origin_from_url(url: str) -> str:
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def _parse_retry_after_seconds(headers: Mapping[str, str] | None) -> float | None:
    if not headers:
        return None
    for key, value in headers.items():
        if str(key).strip().lower() == "retry-after":
            try:
                parsed = float(str(value).strip())
                if parsed >= 0.0:
                    return parsed
            except ValueError:
                return None
    return None


def _rewrite_loopback_to_docker_host(url: str) -> str:
    """Rewrite a validated loopback URL host to ``host.docker.internal``."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host not in _STRICT_LOOPBACK_HOSTS:
        return url
    port = parts.port
    netloc = f"host.docker.internal:{port}" if port is not None else "host.docker.internal"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def detect_escalation_reason(
    *,
    status_code: int = 200,
    html: str = "",
    markdown: str = "",
    console_errors: Sequence[str] = (),
    headers: Mapping[str, str] | None = None,
    url: str = "",
) -> EscalationReason:
    """Deterministically classify whether a page requires Tier-2 escalation."""
    lower_headers: dict[str, str] = {}
    if headers:
        for k, v in headers.items():
            lower_headers[str(k).strip().lower()] = str(v).strip().lower()

    html_l = (html or "").lower()
    md_l = (markdown or "").lower()
    url_l = (url or "").lower()
    errors_l = " ".join(str(e).lower() for e in (console_errors or ()))
    combined_l = f"{url_l}\n{html_l}\n{md_l}\n{errors_l}"

    # 1. CAPTCHA / anti-bot wall (never bypass).
    if any(marker in combined_l for marker in _CAPTCHA_MARKERS):
        return EscalationReason.CAPTCHA_OR_ANTIBOT_WALL

    # 2. Tier-B sensitive action / payment.
    if lower_headers.get("x-fractalpus-tier") == "tier_b" or any(
        marker in combined_l for marker in _TIER_B_MARKERS
    ):
        return EscalationReason.TIER_B_SENSITIVE_ACTION

    # 3. Auth / login / MFA wall.
    if (
        status_code in (401, 403, 407)
        or "www-authenticate" in lower_headers
        or any(marker in combined_l for marker in _AUTH_MARKERS)
    ):
        return EscalationReason.AUTH_LOGIN_OR_MFA_WALL

    # 4. Unsupported web APIs.
    if any(marker in f"{errors_l}\n{html_l}" for marker in _UNSUPPORTED_WEB_API_MARKERS):
        return EscalationReason.UNSUPPORTED_WEB_API

    # 5. Network or TLS mismatch.
    if any(marker in combined_l for marker in _NETWORK_TLS_MARKERS):
        return EscalationReason.NETWORK_OR_TLS_MISMATCH

    # 6. SPA empty root hydration.
    if (
        _SPA_ROOT_RE.search(html or "") is not None
        and _SCRIPT_TAG_RE.search(html or "") is not None
        and len((markdown or "").strip()) < 80
    ):
        return EscalationReason.SPA_EMPTY_ROOT_HYDRATION

    return EscalationReason.NONE


class BloodBrowserMcpClient:
    """Persistent stdio JSON-RPC 2.0 client for ``blood-browser mcp``."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        private_home_dir: str | Path | None = None,
        container_name: str | None = None,
        client_name: str = "fractalpus",
        client_version: str = "3.9.1",
        env: Mapping[str, str] | None = None,
        sidecar_id: str = "",
    ) -> None:
        self._command = tuple(str(arg) for arg in command)
        if not self._command:
            raise ValueError("command must not be empty")
        self.sidecar_id = sidecar_id
        self._is_docker = _is_docker_command(self._command)
        self._container_name = container_name or _extract_docker_container_name(
            self._command
        )
        if self._is_docker and not self._container_name:
            if len(self._command) >= 2 and self._command[1] == "run":
                prefix = (
                    f"fractalpus-{self.sidecar_id}"
                    if self.sidecar_id
                    else "fractalpus-bb"
                )
                self._container_name = f"{prefix}-{uuid.uuid4().hex[:12]}"
        if self._is_docker and self._container_name:
            self._command = _with_docker_container_name(
                self._command, self._container_name
            )
        self._private_home_dir_arg = private_home_dir
        self._private_home_dir: Path | None = None
        self._owns_private_home_dir = False
        self._client_name = str(client_name)
        self._client_version = str(client_version)
        self._extra_env = dict(env) if env is not None else {}

        self._io_lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._stdout_queue: queue.Queue[bytes | None] = queue.Queue()
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_tail: deque[str] = deque(maxlen=40)
        self._next_id = 0
        self._initialized = False
        self._closed = False

    def _prepare_env(self) -> dict[str, str]:
        child_env = dict(os.environ)
        child_env.update(self._extra_env)
        if not self._is_docker:
            if self._private_home_dir_arg is not None:
                validated = validate_private_output_dir(
                    self._private_home_dir_arg,
                    create=True,
                )
                self._private_home_dir = validated
                self._owns_private_home_dir = False
            elif self._private_home_dir is None:
                raw_tmp = tempfile.mkdtemp(prefix="blood_browser_home_")
                try:
                    validated = validate_private_output_dir(raw_tmp, create=True)
                except Exception:
                    shutil.rmtree(raw_tmp, ignore_errors=True)
                    raise
                self._private_home_dir = validated
                self._owns_private_home_dir = True
            cache_dir = self._private_home_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            child_env["HOME"] = str(self._private_home_dir)
            child_env["XDG_CACHE_HOME"] = str(cache_dir)
        return child_env

    def start(self) -> None:
        """Spawn the persistent ``blood-browser mcp`` subprocess."""
        with self._io_lock:
            if self._proc is not None and self._proc.poll() is None:
                return
            self._closed = False
            self._initialized = False
            self._stdout_queue = queue.Queue()
            child_env = self._prepare_env()
            try:
                proc = subprocess.Popen(
                    list(self._command),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=child_env,
                    bufsize=0,
                )
            except OSError as exc:
                raise BloodBrowserProtocolError(
                    f"Failed to start blood-browser MCP process: {exc}"
                ) from exc
            self._proc = proc
            self._stdout_thread = threading.Thread(
                target=self._pump_stdout,
                args=(proc,),
                daemon=True,
                name=f"bb-stdout-{self.sidecar_id or proc.pid}",
            )
            self._stderr_thread = threading.Thread(
                target=self._pump_stderr,
                args=(proc,),
                daemon=True,
                name=f"bb-stderr-{self.sidecar_id or proc.pid}",
            )
            self._stdout_thread.start()
            self._stderr_thread.start()

    def _pump_stdout(self, proc: subprocess.Popen[bytes]) -> None:
        stream = proc.stdout
        if stream is None:
            self._stdout_queue.put(None)
            return
        try:
            while True:
                line = stream.readline()
                if not line:
                    break
                self._stdout_queue.put(line)
        except Exception:
            pass
        finally:
            self._stdout_queue.put(None)

    def _pump_stderr(self, proc: subprocess.Popen[bytes]) -> None:
        stream = proc.stderr
        if stream is None:
            return
        try:
            while True:
                line = stream.readline()
                if not line:
                    break
                self._stderr_tail.append(line.decode("utf-8", errors="replace").rstrip())
        except Exception:
            pass

    def _send_json_locked(self, payload: Mapping[str, Any]) -> None:
        if self._closed or self._proc is None or self._proc.stdin is None:
            raise BloodBrowserProtocolError("MCP stdio pipe is closed.")
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            self._proc.stdin.write(encoded)
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            stderr_hint = " | ".join(list(self._stderr_tail)[-3:])
            raise BloodBrowserProtocolError(
                f"Failed writing to MCP stdin: {exc}"
                + (f" (stderr: {stderr_hint})" if stderr_hint else "")
            ) from exc

    def _recv_response_locked(
        self,
        expected_id: int,
        *,
        timeout_s: float,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + max(0.01, float(timeout_s))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BloodBrowserProtocolError(
                    f"Timed out waiting for MCP response id={expected_id} after {timeout_s}s."
                )
            try:
                raw_line = self._stdout_queue.get(timeout=remaining)
            except queue.Empty as exc:
                raise BloodBrowserProtocolError(
                    f"Timed out waiting for MCP response id={expected_id} after {timeout_s}s."
                ) from exc
            if raw_line is None:
                stderr_hint = " | ".join(list(self._stderr_tail)[-3:])
                raise BloodBrowserProtocolError(
                    "MCP stdout closed unexpectedly."
                    + (f" (stderr: {stderr_hint})" if stderr_hint else "")
                )
            text = raw_line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                msg = json.loads(text)
            except json.JSONDecodeError as exc:
                raise BloodBrowserProtocolError(
                    f"Invalid JSON from MCP stdout: {text[:200]!r}"
                ) from exc
            if not isinstance(msg, dict):
                raise BloodBrowserProtocolError(
                    f"Expected JSON object from MCP stdout, got {type(msg).__name__}."
                )
            # Ignore notifications without matching id.
            if "id" not in msg:
                continue
            if msg.get("id") != expected_id:
                continue
            if "error" in msg and msg["error"] is not None:
                raise BloodBrowserProtocolError(f"MCP JSON-RPC error: {msg['error']}")
            return msg

    def _request_locked(
        self,
        method: str,
        params: Mapping[str, Any],
        *,
        timeout_s: float,
    ) -> dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        self._send_json_locked(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": dict(params),
            }
        )
        return self._recv_response_locked(req_id, timeout_s=timeout_s)

    def initialize(self, *, timeout_s: float = 15.0) -> dict[str, Any]:
        """Perform the MCP ``initialize`` + ``notifications/initialized`` handshake."""
        if self._proc is None:
            self.start()
        with self._io_lock:
            response = self._request_locked(
                "initialize",
                {
                    "protocolVersion": _MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {
                        "name": self._client_name,
                        "version": self._client_version,
                    },
                },
                timeout_s=timeout_s,
            )
            # Pipe mode emits NO reply for notifications/initialized.
            self._send_json_locked(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/initialized",
                    "params": {},
                }
            )
            self._initialized = True
            result = response.get("result")
            return result if isinstance(result, dict) else {"raw": response}

    def list_tools(self, *, timeout_s: float = 15.0) -> list[dict[str, Any]]:
        """Call ``tools/list`` and return the list of tool descriptors."""
        if not self._initialized:
            self.initialize(timeout_s=timeout_s)
        with self._io_lock:
            response = self._request_locked("tools/list", {}, timeout_s=timeout_s)
            result = response.get("result")
            if isinstance(result, dict) and isinstance(result.get("tools"), list):
                return [t for t in result["tools"] if isinstance(t, dict)]
            return []

    def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Call an MCP tool serialized over the persistent stdio pipe."""
        if not self._initialized:
            self.initialize(timeout_s=timeout_s)
        with self._io_lock:
            response = self._request_locked(
                "tools/call",
                {
                    "name": str(name),
                    "arguments": dict(arguments) if arguments is not None else {},
                },
                timeout_s=timeout_s,
            )
            result = response.get("result")
            if not isinstance(result, dict) or not isinstance(result.get("content"), list):
                raise BloodBrowserProtocolError("Missing MCP tool result content.")
            result_dict = result
            is_error = bool(result_dict.get("isError", False))
            clean_text, raw_text, images, content_list = _extract_mcp_content(
                result_dict
            )
            _emit_decision_effect(
                action="call_tool",
                consumer_id="cul.blood_browser_mcp_consumer",
                activation_mechanism="fractalpus/cul/blood_browser_adapter.py:BloodBrowserMcpClient.call_tool",
                before=f"mcp_call:{name}",
                after=f"ok={not is_error}:is_error={is_error}",
                receipt_id=f"mcp:{self.sidecar_id or 'stdio'}:{name}",
                effective=not is_error,
            )
            return {
                "ok": not is_error,
                "is_error": is_error,
                "text": clean_text,
                "raw_text": raw_text,
                "images": images,
                "content": content_list,
                "raw": response,
            }

    def close(self) -> None:
        """Cleanly terminate the exact subprocess PID and remove any Docker container."""
        with self._io_lock:
            if self._closed:
                return
            self._closed = True
            self._initialized = False
            proc = self._proc
            self._proc = None

        exited_cleanly = True
        if proc is not None:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                exited_cleanly = False
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except OSError:
                    pass
            except OSError:
                exited_cleanly = False
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

        if self._stdout_thread is not None:
            self._stdout_thread.join(timeout=1.0)
            self._stdout_thread = None
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=1.0)
            self._stderr_thread = None

        if self._container_name and (not exited_cleanly or self._is_docker):
            try:
                subprocess.run(
                    ["docker", "rm", "-f", self._container_name],
                    capture_output=True,
                    timeout=10.0,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass

        if self._owns_private_home_dir and self._private_home_dir is not None:
            shutil.rmtree(self._private_home_dir, ignore_errors=True)
            self._private_home_dir = None
            self._owns_private_home_dir = False

    def __enter__(self) -> BloodBrowserMcpClient:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class _SidecarEntry:
    __slots__ = (
        "sidecar_id",
        "client",
        "busy",
        "browsers_used",
        "tabs_used",
        "call_timestamps",
    )

    def __init__(self, sidecar_id: str, client: Any) -> None:
        self.sidecar_id = sidecar_id
        self.client = client
        self.busy = False
        self.browsers_used = 0
        self.tabs_used = 0
        self.call_timestamps: deque[float] = deque()


class BloodBrowserSidecarPool:
    """Horizontally sharded sidecar pool with zero arbitrary concurrency caps.

    Spawns fresh sidecar shards whenever all existing shards are busy or reach
    Blood Browser's single-sidecar protocol envelope. Governed by live host
    RAM/CPU headroom and per-origin HTTP 429/503 AIMD backoff.
    """

    def __init__(
        self,
        *,
        client_factory: Callable[[str], Any] | None = None,
        command: Sequence[str] | None = None,
        per_tab_ram_mb: float = 32.0,
        headroom_probe: Callable[[], Mapping[str, Any]] | None = None,
        clock_fn: Callable[[], float] | None = None,
        docker_image: str = "blood-bench-wsl2:local",
    ) -> None:
        self._client_factory = client_factory
        self._command = tuple(str(arg) for arg in command) if command else None
        self._per_tab_ram_mb = max(1.0, float(per_tab_ram_mb))
        self._headroom_probe = (
            headroom_probe if headroom_probe is not None else probe_live_host_headroom
        )
        self._clock = clock_fn if clock_fn is not None else time.monotonic
        self._docker_image = str(docker_image)

        self._lock = threading.Lock()
        self._shards: dict[str, _SidecarEntry] = {}
        self._shard_seq = 0
        self._origin_backoff_s: dict[str, float] = {}
        self._origin_backoff_until: dict[str, float] = {}

    @property
    def shard_count(self) -> int:
        with self._lock:
            return len(self._shards)

    @property
    def sidecar_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._shards.keys())

    def set_command(self, command: Sequence[str]) -> None:
        """Configure the command used to spawn new sidecars when no factory is set."""
        with self._lock:
            self._command = tuple(str(arg) for arg in command)

    def recommended_parallelism(self) -> int:
        """Advisory parallelism estimate derived solely from live available host RAM."""
        try:
            headroom = self._headroom_probe()
        except Exception:
            return 1
        avail_bytes = headroom.get("ram_available_bytes")
        if not isinstance(avail_bytes, (int, float)) or avail_bytes <= 0:
            return 1
        per_tab_bytes = self._per_tab_ram_mb * 1024.0 * 1024.0
        estimate = int(avail_bytes // per_tab_bytes)
        return max(1, estimate)

    def record_http_status(
        self,
        origin: str,
        status_code: int,
        *,
        retry_after_s: float | None = None,
    ) -> float:
        """Update per-origin AIMD backoff on HTTP 429/503 or 2xx/3xx responses."""
        norm_origin = (origin or "").strip().lower().rstrip("/")
        if not norm_origin:
            return 0.0
        now = self._clock()
        with self._lock:
            if status_code in (429, 503):
                prev = self._origin_backoff_s.get(norm_origin, 0.0)
                if retry_after_s is not None and retry_after_s > 0:
                    backoff = float(retry_after_s)
                else:
                    backoff = 0.5 if prev <= 0.0 else min(60.0, prev * 2.0)
                self._origin_backoff_s[norm_origin] = backoff
                self._origin_backoff_until[norm_origin] = now + backoff
                return backoff
            if 200 <= status_code < 400:
                prev = self._origin_backoff_s.get(norm_origin, 0.0)
                if prev > 0.0:
                    decayed = max(0.0, prev * 0.5)
                    if decayed < 0.05:
                        self._origin_backoff_s.pop(norm_origin, None)
                        self._origin_backoff_until.pop(norm_origin, None)
                        return 0.0
                    self._origin_backoff_s[norm_origin] = decayed
                    self._origin_backoff_until[norm_origin] = now + decayed
                    return decayed
            return 0.0

    def get_origin_backoff_s(self, origin: str) -> float:
        """Return remaining backoff delay in seconds for *origin*."""
        norm_origin = (origin or "").strip().lower().rstrip("/")
        if not norm_origin:
            return 0.0
        now = self._clock()
        with self._lock:
            until = self._origin_backoff_until.get(norm_origin)
            if until is None:
                return 0.0
            remaining = until - now
            if remaining <= 0.0:
                self._origin_backoff_until.pop(norm_origin, None)
                return 0.0
            return remaining

    def _shard_has_envelope_locked(self, entry: _SidecarEntry, now: float) -> bool:
        if entry.browsers_used >= _PROTOCOL_MAX_BROWSERS_PER_SIDECAR:
            return False
        if entry.tabs_used >= _PROTOCOL_MAX_TABS_PER_BROWSER:
            return False
        cutoff = now - 1.0
        while entry.call_timestamps and entry.call_timestamps[0] < cutoff:
            entry.call_timestamps.popleft()
        if len(entry.call_timestamps) >= _PROTOCOL_MAX_CALLS_PER_SEC_PER_SIDECAR:
            return False
        return True

    def _spawn_client_locked(self, sidecar_id: str) -> Any:
        if self._client_factory is not None:
            return self._client_factory(sidecar_id)
        if not self._command:
            raise BloodBrowserProtocolError(
                "No client_factory or command configured for BloodBrowserSidecarPool."
            )
        cmd = self._command
        container_name: str | None = None
        if _is_docker_command(cmd):
            container_name = f"fractalpus-{sidecar_id}"
            cmd = _with_docker_container_name(cmd, container_name)
        return BloodBrowserMcpClient(
            cmd,
            container_name=container_name,
            sidecar_id=sidecar_id,
        )

    def acquire(self, *, timeout_s: float = 30.0) -> tuple[str, Any]:
        """Acquire an idle shard or spawn a fresh sidecar shard."""
        now = self._clock()
        reused: tuple[str, Any] | None = None
        with self._lock:
            for entry in self._shards.values():
                if not entry.busy and self._shard_has_envelope_locked(entry, now):
                    entry.busy = True
                    entry.browsers_used += 1
                    entry.tabs_used += 1
                    entry.call_timestamps.append(now)
                    reused = (entry.sidecar_id, entry.client)
                    break

            if reused is None:
                self._shard_seq += 1
                sidecar_id = f"bb-{self._shard_seq}-{uuid.uuid4().hex[:8]}"
                client = self._spawn_client_locked(sidecar_id)
                entry = _SidecarEntry(sidecar_id, client)
                entry.busy = True
                entry.browsers_used = 1
                entry.tabs_used = 1
                entry.call_timestamps.append(now)
                self._shards[sidecar_id] = entry

        if reused is not None:
            reused_id, reused_client = reused
            _emit_decision_effect(
                action="acquire",
                consumer_id="cul.blood_browser_pool_consumer",
                activation_mechanism="fractalpus/cul/blood_browser_adapter.py:BloodBrowserSidecarPool.acquire",
                before="unleased",
                after=f"leased:{reused_id}",
                receipt_id=reused_id,
                effective=True,
            )
            return reused_id, reused_client

        if isinstance(client, BloodBrowserMcpClient):
            try:
                client.start()
                client.initialize(timeout_s=min(15.0, float(timeout_s)))
            except Exception:
                self.release(sidecar_id, failed=True)
                _emit_decision_effect(
                    action="acquire",
                    consumer_id="cul.blood_browser_pool_consumer",
                    activation_mechanism="fractalpus/cul/blood_browser_adapter.py:BloodBrowserSidecarPool.acquire",
                    before="unleased",
                    after="acquire_failed",
                    receipt_id=sidecar_id,
                    effective=False,
                    crashed=True,
                )
                raise

        _emit_decision_effect(
            action="acquire",
            consumer_id="cul.blood_browser_pool_consumer",
            activation_mechanism="fractalpus/cul/blood_browser_adapter.py:BloodBrowserSidecarPool.acquire",
            before="unleased",
            after=f"leased:{sidecar_id}",
            receipt_id=sidecar_id,
            effective=True,
        )
        return sidecar_id, client

    def release(self, sidecar_id: str, *, failed: bool = False) -> None:
        """Release a leased sidecar shard, discarding it if ``failed=True``."""
        to_close: Any = None
        with self._lock:
            entry = self._shards.get(sidecar_id)
            if entry is None:
                return
            if failed:
                self._shards.pop(sidecar_id, None)
                to_close = entry.client
            else:
                entry.busy = False
        if to_close is not None:
            close_fn = getattr(to_close, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    @contextmanager
    def lease(self, *, timeout_s: float = 30.0) -> Iterator[tuple[str, Any]]:
        """Context manager acquiring and cleanly releasing a sidecar shard."""
        sidecar_id, client = self.acquire(timeout_s=timeout_s)
        failed = False
        try:
            yield sidecar_id, client
        except BaseException:
            failed = True
            raise
        finally:
            self.release(sidecar_id, failed=failed)

    def close(self) -> None:
        """Close and remove every spawned sidecar shard."""
        with self._lock:
            clients = [entry.client for entry in self._shards.values()]
            self._shards.clear()
        for client in clients:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def _preflight_human_gate(
    response: Any, status: int, headers: Mapping[str, str], url: str, deadline: float
) -> EscalationReason:
    """Check headers first, then scan the body without retaining a full page."""
    reason = detect_escalation_reason(status_code=status, headers=headers, url=url)
    if reason.requires_human:
        return reason
    if headers.get("content-encoding", "identity").strip().lower() != "identity":
        raise BrowserPreflightError("Cannot inspect encoded preflight content.")

    # Preserve markers split across adjacent reads. Never accept a truncated prefix.
    overlap = max(map(len, (*_CAPTCHA_MARKERS, *_TIER_B_MARKERS, *_AUTH_MARKERS)))
    tail = ""
    size = 0
    while True:
        chunk = response.read(64 * 1024)
        if time.monotonic() > deadline:
            raise BrowserPreflightError("Preflight body inspection timed out.")
        if chunk == b"":
            break
        size += len(chunk)
        text = tail + chunk.decode("utf-8", errors="replace")
        reason = detect_escalation_reason(html=text)
        if reason.requires_human:
            return reason
        tail = text[-overlap:]
    if "content-length" in headers and size != int(headers["content-length"]):
        raise BrowserPreflightError("Incomplete preflight body.")
    return EscalationReason.NONE


class BloodBrowserSwarmAdapter:
    """Fail-closed Tier-0/1 Blood Browser adapter for Fractalpus."""

    def __init__(
        self,
        *,
        config: BloodBrowserConfig | None = None,
        tier_policy: TierPolicy | None = None,
        pool: BloodBrowserSidecarPool | None = None,
        affinity_cache: TierAffinityCache | None = None,
        dns_resolver: Callable[[str], Sequence[str]] | None = None,
        probe_fn: Callable[..., BloodBrowserRuntimeProbe] | None = None,
        preflight_opener_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._config = config if config is not None else load_blood_browser_config()
        self._tier_policy = tier_policy if tier_policy is not None else TierPolicy()
        self._pool = (
            pool
            if pool is not None
            else BloodBrowserSidecarPool(
                per_tab_ram_mb=self._config.per_tab_ram_mb,
                docker_image=self._config.docker_image,
            )
        )
        self._owns_pool = pool is None
        self._affinity_cache = (
            affinity_cache
            if affinity_cache is not None
            else TierAffinityCache(default_ttl_sec=self._config.affinity_ttl_sec)
        )
        self._dns_resolver = dns_resolver
        self._probe_fn = (
            probe_fn if probe_fn is not None else probe_blood_browser_runtime
        )
        self._preflight_opener_factory = preflight_opener_factory

    def _assert_kill_switch_clear(self) -> None:
        if (
            self._tier_policy.is_kill_switch_engaged()
            or os.environ.get("FRACTALPUS_CUL_KILL_SWITCH", "").strip() == "1"
        ):
            raise KillSwitchError("CUL kill switch is engaged; halting Blood Browser.")

    def is_available(self, *, force: bool = False) -> bool:
        """Return True if a runnable Blood Browser backend is currently available."""
        probe = self._probe_fn(self._config, force=force)
        return bool(probe.available)

    def validate_destination(
        self, url: str, *, loopback_grant: SignedLoopbackGrant | None = None
    ) -> tuple[str, str, int, str]:
        """Check the kill switch and destination using this adapter's DNS policy."""
        self._assert_kill_switch_clear()
        return validate_headless_browse_url(
            url,
            loopback_grant=loopback_grant,
            block_https_downgrade=self._config.block_https_downgrade,
            dns_resolver=self._dns_resolver,
        )

    def _build_preflight_opener(self) -> Any:
        if self._preflight_opener_factory is not None:
            return self._preflight_opener_factory()
        return urllib.request.build_opener(_NoRedirectHandler())

    def _preflight_redirects(
        self,
        initial_url: str,
        *,
        headers: Mapping[str, str],
        timeout_s: float,
    ) -> tuple[str, int, dict[str, str], int, EscalationReason]:
        current_url = initial_url
        current_scheme = urlsplit(current_url).scheme.lower()
        redirect_hops = 0
        opener = self._build_preflight_opener()

        while True:
            self._assert_kill_switch_clear()
            reason = detect_escalation_reason(url=current_url)
            if reason.requires_human:
                return current_url, 0, {}, redirect_hops, reason
            origin = _origin_from_url(current_url)
            req = urllib.request.Request(
                current_url,
                headers=dict(headers),
                method="GET",
            )
            req.add_header("Accept-Encoding", "identity")
            deadline = time.monotonic() + float(timeout_s)
            try:
                response = opener.open(req, timeout=min(15.0, float(timeout_s)))
            except urllib.error.HTTPError as exc:
                # The no-redirect handler exposes each 3xx as an HTTPError.
                response = exc
            with response as resp:
                status_code = int(getattr(resp, "status", None) or resp.getcode())
                resp_headers = {
                    str(k).strip().lower(): str(v) for k, v in resp.headers.items()
                }
                reason = _preflight_human_gate(
                    resp, status_code, resp_headers, current_url, deadline
                )

            retry_after = _parse_retry_after_seconds(resp_headers)
            if status_code in (429, 503):
                self._pool.record_http_status(
                    origin,
                    status_code,
                    retry_after_s=retry_after,
                )
            elif 200 <= status_code < 400:
                self._pool.record_http_status(origin, status_code)

            if reason.requires_human:
                return current_url, status_code, resp_headers, redirect_hops, reason
            if status_code in _REDIRECT_STATUSES:
                location = resp_headers.get("location", "").strip()
                if not location:
                    raise BrowserPreflightError("Redirect missing Location header.")
                next_url = urljoin(current_url, location)
                validate_headless_browse_url(
                    next_url,
                    previous_scheme=current_scheme,
                    block_https_downgrade=self._config.block_https_downgrade,
                    dns_resolver=self._dns_resolver,
                )
                redirect_hops += 1
                if redirect_hops > self._config.max_redirects:
                    raise SsrfBlockedError(
                        f"Exceeded max_redirects ({self._config.max_redirects}) for '{initial_url}'."
                    )
                current_url = next_url
                current_scheme = urlsplit(current_url).scheme.lower()
                continue

            if not 200 <= status_code < 300 or status_code == 206:
                raise BrowserPreflightError(f"Preflight rejected HTTP {status_code}.")
            return current_url, status_code, resp_headers, redirect_hops, reason

    def _emit_fetch_effect(self, res: BloodBrowserFetchResult) -> BloodBrowserFetchResult:
        _emit_decision_effect(
            action="fetch",
            consumer_id="cul.blood_browser_fetch_consumer",
            activation_mechanism="fractalpus/cul/blood_browser_adapter.py:BloodBrowserSwarmAdapter.fetch",
            before="unfetched",
            after=f"status={res.status_code}:ok={res.ok}:backend={res.backend_kind}",
            receipt_id=res.sidecar_id or f"bb_fetch:{res.status_code}:{res.backend_kind}",
            effective=bool(res.ok),
        )
        return res

    def _empty_result(
        self,
        *,
        url: str,
        final_url: str,
        status_code: int,
        requires_tier2: bool,
        escalation_reason: EscalationReason,
        backend_kind: str,
        start_mono: float,
        error: str | None = None,
        redirect_hops: int = 0,
    ) -> BloodBrowserFetchResult:
        fenced = fence_web_content_with_telemetry("", source_url=final_url)
        return self._emit_fetch_effect(
            BloodBrowserFetchResult(
                ok=False,
                url=url,
                final_url=final_url,
                status_code=status_code,
                title="",
                markdown="",
                html="",
                fenced_content=fenced,
                telemetry=fenced.telemetry,
                requires_tier2=requires_tier2,
                escalation_reason=escalation_reason,
                backend_kind=backend_kind,
                elapsed_ms=(time.monotonic() - start_mono) * 1000.0,
                redirect_hops=redirect_hops,
                error=error,
            )
        )

    def _execute_mcp_fetch(
        self,
        client: Any,
        nav_url: str,
        *,
        include_html: bool,
        include_tree: bool,
        include_elements: bool,
        capture_screenshot: bool,
        validated_capture_path: Path | None,
        timeout_s: float,
        clear_cookies: bool,
    ) -> tuple[str, str, str, str, str | None]:
        markdown = ""
        html = ""
        tree = ""
        elements = ""
        saved_capture: str | None = None
        try:
            goto_res = client.call_tool(
                "goto",
                {"url": nav_url},
                timeout_s=timeout_s,
            )
            if goto_res.get("is_error") or goto_res.get("ok", True) is not True:
                # Do not read the previous document or reclassify a navigation
                # refusal as a rendering limitation eligible for another engine.
                raise PermissionDeniedError("MCP navigation failed or was refused.")

            md_res = client.call_tool("markdown", {}, timeout_s=timeout_s)
            if not md_res.get("is_error"):
                markdown = str(md_res.get("text", ""))

            if include_html:
                html_res = client.call_tool("html", {}, timeout_s=timeout_s)
                if not html_res.get("is_error"):
                    html = str(html_res.get("text", ""))

            if include_tree:
                tree_res = client.call_tool("tree", {}, timeout_s=timeout_s)
                if not tree_res.get("is_error"):
                    tree = str(tree_res.get("text", ""))

            if include_elements:
                elem_res = client.call_tool("elements", {}, timeout_s=timeout_s)
                if not elem_res.get("is_error"):
                    elements = str(elem_res.get("text", ""))

            if capture_screenshot or validated_capture_path is not None:
                shot_res = client.call_tool("screenshot", {}, timeout_s=timeout_s)
                images = shot_res.get("images") or []
                if validated_capture_path is not None and images:
                    _write_bytes_atomic(validated_capture_path, bytes(images[0]))
                    saved_capture = str(validated_capture_path)
        finally:
            if clear_cookies:
                # Lease.__exit__ retires the client on any exception. Never release
                # it as idle without an explicit successful MCP acknowledgement.
                try:
                    cleared = client.call_tool(
                        "cookies",
                        {"action": "clear"},
                        timeout_s=min(5.0, float(timeout_s)),
                    )
                except Exception as exc:
                    raise CookieIsolationError("Cookie cleanup failed.") from exc
                if (
                    not isinstance(cleared, Mapping)
                    or cleared.get("is_error", False) is not False
                    or cleared.get("ok", True) is not True
                    or ("ok" not in cleared and "is_error" not in cleared)
                ):
                    raise CookieIsolationError("Cookie cleanup was not acknowledged.")

        return markdown, html, tree, elements, saved_capture

    def fetch(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: Mapping[str, str] | None = None,
        profile_dir: str = "",
        requires_auth: bool = False,
        raise_on_auth_error: bool = False,
        loopback_grant: SignedLoopbackGrant | None = None,
        capture_path: str | Path | None = None,
        capture_screenshot: bool = False,
        include_html: bool = True,
        include_tree: bool = False,
        include_elements: bool = False,
        timeout_s: float = 30.0,
    ) -> BloodBrowserFetchResult:
        """Fetch *url* through Blood Browser MCP stdio with fail-closed gates."""
        start_mono = time.monotonic()

        # Condition 0: Kill switch on entry.
        self._assert_kill_switch_clear()

        # Condition 1: Unauthenticated-only gate.
        try:
            clean_headers = validate_unauthenticated_headers(
                headers,
                profile_dir=profile_dir,
                url=url,
                method=method,
            )
            if requires_auth:
                raise AuthCredentialRejectedError(
                    "Blood Browser is unauthenticated-only; requires_auth=True must escalate to Tier-2."
                )
        except AuthCredentialRejectedError as exc:
            if raise_on_auth_error:
                raise
            return self._empty_result(
                url=url,
                final_url=url,
                status_code=0,
                requires_tier2=True,
                escalation_reason=EscalationReason.AUTH_SESSION_REQUIRED,
                backend_kind="unauthenticated_gate",
                start_mono=start_mono,
                error=str(exc),
            )

        # Condition 3a: Hard Privacy Rail pre-flight before any network I/O.
        validated_capture_path: Path | None = None
        if capture_path is not None:
            validated_capture_path = validate_private_capture_path(capture_path)

        # Condition 2: SSRF + DNS rebind + single-use loopback grant validation.
        _scheme, host, _port, _resolved_ip = self.validate_destination(
            url, loopback_grant=loopback_grant
        )
        used_loopback_grant = (
            loopback_grant is not None and host in _STRICT_LOOPBACK_HOSTS
        )

        # Per-hop non-redirect-following pre-flight check.
        try:
            final_url, status_code, resp_headers, redirect_hops, gate = (
                self._preflight_redirects(url, headers=clean_headers, timeout_s=timeout_s)
            )
        except TerminalUIError:
            raise
        except Exception as exc:
            raise BrowserPreflightError("Browser preflight could not be completed.") from exc
        if gate.requires_human:
            return self._empty_result(
                url=url,
                final_url=final_url,
                status_code=status_code,
                requires_tier2=True,
                escalation_reason=gate,
                backend_kind="preflight_gate",
                start_mono=start_mono,
                error="Human clearance required before navigation.",
                redirect_hops=redirect_hops,
            )

        # Runtime availability probe.
        self._assert_kill_switch_clear()
        probe = self._probe_fn(self._config, force=False)
        if not probe.available:
            return self._empty_result(
                url=url,
                final_url=final_url,
                status_code=status_code,
                requires_tier2=True,
                escalation_reason=EscalationReason.BLOOD_BINARY_UNAVAILABLE,
                backend_kind="unavailable",
                start_mono=start_mono,
                error=probe.reason,
                redirect_hops=redirect_hops,
            )

        # Docker Desktop Windows loopback grant path uses an ephemeral container.
        final_host = (urlsplit(final_url).hostname or "").lower().rstrip(".")
        use_ephemeral_docker = (
            used_loopback_grant
            and final_host in _STRICT_LOOPBACK_HOSTS
            and probe.backend_kind == "docker"
            and bool(probe.binary_path)
        )
        sidecar_id = ""
        markdown = ""
        html = ""
        tree = ""
        elements = ""
        saved_capture: str | None = None

        if use_ephemeral_docker:
            nav_url = _rewrite_loopback_to_docker_host(final_url)
            ephemeral_name = f"fractalpus-grant-{uuid.uuid4().hex[:10]}"
            sidecar_id = ephemeral_name
            ephemeral_cmd = build_docker_mcp_command(
                Path(str(probe.binary_path)).parent,
                docker_image=self._config.docker_image,
                allow_private_networks=True,
                add_host_gateway=True,
                container_name=ephemeral_name,
            )
            ephemeral = BloodBrowserMcpClient(
                ephemeral_cmd,
                container_name=ephemeral_name,
                sidecar_id=ephemeral_name,
            )
            try:
                ephemeral.start()
                ephemeral.initialize(timeout_s=min(15.0, float(timeout_s)))
                (
                    markdown,
                    html,
                    tree,
                    elements,
                    saved_capture,
                ) = self._execute_mcp_fetch(
                    ephemeral,
                    nav_url,
                    include_html=include_html,
                    include_tree=include_tree,
                    include_elements=include_elements,
                    capture_screenshot=capture_screenshot,
                    validated_capture_path=validated_capture_path,
                    timeout_s=timeout_s,
                    clear_cookies=False,
                )
            finally:
                ephemeral.close()
        else:
            if probe.command and self._owns_pool:
                self._pool.set_command(probe.command)
            with self._pool.lease(timeout_s=timeout_s) as (leased_id, client):
                sidecar_id = leased_id
                (
                    markdown,
                    html,
                    tree,
                    elements,
                    saved_capture,
                ) = self._execute_mcp_fetch(
                    client,
                    final_url,
                    include_html=include_html,
                    include_tree=include_tree,
                    include_elements=include_elements,
                    capture_screenshot=capture_screenshot,
                    validated_capture_path=validated_capture_path,
                    timeout_s=timeout_s,
                    clear_cookies=True,
                )

        # Canonical untrusted web content fencing + injection telemetry.
        raw_for_fence = markdown if markdown else html
        fenced = fence_web_content_with_telemetry(raw_for_fence, source_url=final_url)
        escalation_reason = detect_escalation_reason(
            status_code=status_code,
            html=html,
            markdown=markdown,
            headers=resp_headers,
            url=final_url,
        )
        requires_tier2 = escalation_reason is not EscalationReason.NONE
        if escalation_reason in (
            EscalationReason.SPA_EMPTY_ROOT_HYDRATION,
            EscalationReason.UNSUPPORTED_WEB_API,
        ):
            parsed_final = urlsplit(final_url)
            self._affinity_cache.record(
                _origin_from_url(final_url),
                parsed_final.path or "/",
                tier=self._config.fallback_tier,
                reason=escalation_reason,
                ttl_sec=self._config.affinity_ttl_sec,
            )

        return self._emit_fetch_effect(
            BloodBrowserFetchResult(
                ok=not escalation_reason.requires_human,
                url=url,
                final_url=final_url,
                status_code=status_code,
                title=_extract_title(html),
                markdown=markdown,
                html=html,
                fenced_content=fenced,
                telemetry=fenced.telemetry,
                requires_tier2=requires_tier2,
                escalation_reason=escalation_reason,
                backend_kind=probe.backend_kind,
                elapsed_ms=(time.monotonic() - start_mono) * 1000.0,
                redirect_hops=redirect_hops,
                capture_path=saved_capture,
                tree=tree,
                elements=elements,
                sidecar_id=sidecar_id,
            )
        )

    async def afetch(self, url: str, **kwargs: Any) -> BloodBrowserFetchResult:
        """Async wrapper delegating to ``self.fetch()`` via ``asyncio.to_thread``."""
        return await asyncio.to_thread(self.fetch, url, **kwargs)

    def close(self) -> None:
        """Close the underlying sidecar pool if owned by this adapter."""
        if self._owns_pool:
            self._pool.close()

    def __enter__(self) -> BloodBrowserSwarmAdapter:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


__all__ = [
    "BloodBrowserFetchResult",
    "BloodBrowserMcpClient",
    "BloodBrowserProtocolError",
    "BloodBrowserSidecarPool",
    "BloodBrowserSwarmAdapter",
    "BrowserPreflightError",
    "CookieIsolationError",
    "EscalationReason",
    "TierAffinityCache",
    "TierAffinityEntry",
    "detect_escalation_reason",
]
