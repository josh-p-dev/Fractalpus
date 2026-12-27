"""Dual-mode real-browser bridge for Fractalpus CDP swarms.

Supports two real (non-headless) browser acquisition modes:
1. ``attach_user`` — attaches to an already-running local user browser via a
   loopback Chrome DevTools Protocol (CDP) endpoint, preserves all existing user
   tabs, isolates swarm work into a dedicated background window tagged with a
   tab group label, and NEVER closes user tabs or terminates the user browser.
2. ``persistent_profile`` — launches a real headed Chromium-family browser backed
   by a persistent user-data directory on disk (without ``--headless``,
   ``--disable-extensions``, or ``--disable-gpu``) and preserves that directory
   across restarts.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fractalpus.cul.cdp_channel import (
    CDPChannelManager,
    CDPTabSession,
    CDPTransport,
    CHROMIUM_ANTI_THROTTLING_FLAGS,
    DEFAULT_DISK_CACHE_SIZE_BYTES,
    PROFILE_LOCK_FILENAME,
    ProfileDirectoryLock,
    TargetAllowlist,
    WebSocketCDPTransport,
    WindowsJobObject,
    _DEVTOOLS_WS_RE,
    _normalize_origin,
    _register_browser_pid,
    _unregister_browser_pid,
    find_chromium_executable,
    redact_cdp_tokens,
    redact_cdp_value,
)
from fractalpus.cul.errors import BlockedOriginError, BridgeError, PermissionDeniedError

logger = logging.getLogger(__name__)

DEFAULT_SWARM_TAB_GROUP_NAME = "Fractalpus Swarm"
DEFAULT_SWARM_TAB_GROUP_COLOR = "purple"
DEFAULT_CDP_PORTS: tuple[int, ...] = (9222, 9223, 9224, 9229)

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


def _emit_cul_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.cul.real_browser_bridge"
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
        "provenance": "live_execution",
        "crash_count": int(crash_count),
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
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


@dataclass(frozen=True)
class DiscoveredCDPEndpoint:
    """Validated local loopback CDP endpoint metadata."""

    browser_name: str
    port: int
    http_url: str
    browser_ws_url: str
    user_data_dir: str = ""
    source: str = "port_probe"
    browser_version: str = ""
    protocol_version: str = ""

    def to_dict(self, *, redact: bool = True) -> dict[str, Any]:
        """Serialize endpoint metadata to a plain dictionary."""
        data = asdict(self)
        if redact and data.get("browser_ws_url"):
            data["browser_ws_url"] = redact_cdp_tokens(data["browser_ws_url"])
        return data


@dataclass(frozen=True)
class SwarmTabHandle:
    """Handle for a swarm-owned browser tab created via CDP."""

    target_id: str
    session_id: str
    url: str
    origin: str
    tab_group_name: str = DEFAULT_SWARM_TAB_GROUP_NAME
    tab_group_color: str = DEFAULT_SWARM_TAB_GROUP_COLOR
    window_id: int | None = None
    managed_by_swarm: bool = True

    def to_dict(self) -> dict[str, Any]:
        """Serialize tab handle metadata to a plain dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class BridgeAttachResult:
    """Summary describing an active real-browser session or process."""

    mode: str
    http_url: str
    browser_ws_url: str
    browser_name: str
    profile_dir: str
    tab_group_name: str
    tab_group_color: str
    pid: int | None
    user_tabs_preserved: int
    launch_hint: str = ""

    def to_dict(self, *, redact: bool = True) -> dict[str, Any]:
        """Serialize attachment metadata to a plain dictionary."""
        data = asdict(self)
        if redact and data.get("browser_ws_url"):
            data["browser_ws_url"] = redact_cdp_tokens(data["browser_ws_url"])
        return data


def _validate_loopback_http_endpoint(url: str) -> tuple[str, int, str]:
    """Validate that *url* is a loopback ``http``/``https`` CDP URL.

    Returns ``(normalized_http_url, port, host)`` or raises
    :class:`BlockedOriginError`.
    """
    raw = (url or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise BlockedOriginError(
            f"Unsupported CDP HTTP URL scheme: {parsed.scheme!r}",
            details={"url": raw},
        )
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise BlockedOriginError(
            f"CDP attachment is restricted to loopback hosts {sorted(_LOOPBACK_HOSTS)}, got {host!r}",
            details={"url": raw, "host": host},
        )
    default_port = 443 if parsed.scheme == "https" else 80
    try:
        port = int(parsed.port or default_port)
    except ValueError as exc:
        raise BlockedOriginError(
            f"Invalid port in CDP HTTP URL: {raw!r}",
            details={"url": raw},
        ) from exc
    if not (1 <= port <= 65535):
        raise BlockedOriginError(
            f"CDP port out of valid range (1..65535): {port}",
            details={"url": raw, "port": port},
        )
    host_display = f"[{host}]" if ":" in host else host
    base_path = parsed.path.rstrip("/")
    normalized = f"{parsed.scheme.lower()}://{host_display}:{port}{base_path}"
    return normalized, port, host


def _validate_loopback_ws_url(ws_url: str) -> str:
    """Validate that *ws_url* is a loopback ``ws``/``wss`` URL.

    Returns the stripped WebSocket URL or raises :class:`BlockedOriginError`.
    """
    raw = (ws_url or "").strip()
    redacted = redact_cdp_tokens(raw)
    parsed = urlparse(raw)
    if parsed.scheme not in ("ws", "wss"):
        raise BlockedOriginError(
            f"Unsupported CDP WebSocket URL scheme: {parsed.scheme!r}",
            details={"ws_url": redacted},
        )
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise BlockedOriginError(
            f"CDP WebSocket URL is restricted to loopback hosts {sorted(_LOOPBACK_HOSTS)}, got {host!r}",
            details={"ws_url": redacted, "host": host},
        )
    return raw


def _http_get_json(url: str, *, method: str = "GET", timeout: float = 2.0) -> Any:
    """Issue a JSON HTTP request against a validated loopback CDP endpoint."""
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _infer_browser_name(version_info: dict[str, Any], fallback: str = "chromium") -> str:
    """Infer a concise browser family name from ``/json/version`` metadata."""
    browser_field = str(version_info.get("Browser") or "").lower()
    if "edg" in browser_field:
        return "edge"
    if "brave" in browser_field:
        return "brave"
    if "chrome" in browser_field:
        return "chrome"
    if "chromium" in browser_field:
        return "chromium"
    return fallback


def _infer_browser_name_from_executable(executable: str) -> str:
    """Infer browser family name from an executable path."""
    lower = executable.lower()
    if "msedge" in lower or "edge" in lower:
        return "edge"
    if "brave" in lower:
        return "brave"
    if "chrome" in lower and "chromium" not in lower:
        return "chrome"
    return "chromium"


def get_candidate_user_data_dirs(platform: str | None = None) -> list[tuple[str, Path]]:
    """Return candidate ``(browser_name, user_data_dir)`` pairs for the OS."""
    plat = (platform or sys.platform).lower()
    if plat.startswith("win"):
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return [
            ("chrome", base / "Google" / "Chrome" / "User Data"),
            ("edge", base / "Microsoft" / "Edge" / "User Data"),
            ("brave", base / "BraveSoftware" / "Brave-Browser" / "User Data"),
            ("chromium", base / "Chromium" / "User Data"),
        ]
    if plat == "darwin" or plat.startswith("mac"):
        base = Path.home() / "Library" / "Application Support"
        return [
            ("chrome", base / "Google" / "Chrome"),
            ("edge", base / "Microsoft Edge"),
            ("brave", base / "BraveSoftware" / "Brave-Browser"),
            ("chromium", base / "Chromium"),
        ]
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return [
        ("chrome", base / "google-chrome"),
        ("edge", base / "microsoft-edge"),
        ("brave", base / "BraveSoftware" / "Brave-Browser"),
        ("chromium", base / "chromium"),
    ]


def _probe_cdp_http_endpoint(
    http_url: str,
    *,
    port: int,
    browser_name: str = "chromium",
    user_data_dir: str = "",
    source: str = "port_probe",
    timeout: float = 0.5,
    raise_on_blocked_ws: bool = False,
) -> DiscoveredCDPEndpoint | None:
    """Query ``/json/version`` on a loopback CDP HTTP URL and validate its WS URL."""
    normalized_http, resolved_port, _ = _validate_loopback_http_endpoint(http_url)
    try:
        version = _http_get_json(f"{normalized_http}/json/version", timeout=timeout)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(version, dict):
        return None
    ws_raw = version.get("webSocketDebuggerUrl")
    if not isinstance(ws_raw, str) or not ws_raw.strip():
        return None
    try:
        ws_url = _validate_loopback_ws_url(ws_raw)
    except BlockedOriginError:
        if raise_on_blocked_ws:
            raise
        logger.warning(
            "Rejecting CDP endpoint %s with non-loopback webSocketDebuggerUrl: %s",
            normalized_http,
            redact_cdp_tokens(ws_raw),
        )
        return None
    return DiscoveredCDPEndpoint(
        browser_name=_infer_browser_name(version, fallback=browser_name),
        port=resolved_port if resolved_port else port,
        http_url=normalized_http,
        browser_ws_url=ws_url,
        user_data_dir=user_data_dir,
        source=source,
        browser_version=str(version.get("Browser") or ""),
        protocol_version=str(version.get("Protocol-Version") or ""),
    )


def _parse_devtools_active_port(active_port_file: Path) -> tuple[int, str] | None:
    """Parse ``DevToolsActivePort`` returning ``(port, ws_path)`` or ``None``."""
    try:
        lines = [line.strip() for line in active_port_file.read_text(encoding="utf-8").splitlines()]
    except OSError:
        return None
    if not lines or not lines[0].isdigit():
        return None
    port = int(lines[0])
    if not (1 <= port <= 65535):
        return None
    ws_path = lines[1] if len(lines) >= 2 else ""
    return port, ws_path


def discover_local_cdp_endpoints(
    *,
    ports: Sequence[int] = DEFAULT_CDP_PORTS,
    custom_port: int | None = None,
    user_data_dirs: Sequence[tuple[str, Path]] | None = None,
    timeout: float = 0.5,
) -> list[DiscoveredCDPEndpoint]:
    """Discover live loopback CDP endpoints via port probing and ``DevToolsActivePort``."""
    endpoints_by_key: dict[tuple[int, str], DiscoveredCDPEndpoint] = {}

    candidate_ports: list[int] = []
    if custom_port is not None:
        cp = int(custom_port)
        if 1 <= cp <= 65535:
            candidate_ports.append(cp)
    for raw_port in ports:
        p = int(raw_port)
        if 1 <= p <= 65535 and p not in candidate_ports:
            candidate_ports.append(p)

    for port in candidate_ports:
        endpoint = _probe_cdp_http_endpoint(
            f"http://127.0.0.1:{port}",
            port=port,
            source="port_probe",
            timeout=timeout,
        )
        if endpoint is not None:
            key = (endpoint.port, endpoint.browser_ws_url)
            if key not in endpoints_by_key:
                endpoints_by_key[key] = endpoint

    dirs = list(user_data_dirs) if user_data_dirs is not None else get_candidate_user_data_dirs()
    for browser_name, dir_path in dirs:
        active_port_file = Path(dir_path) / "DevToolsActivePort"
        if not active_port_file.is_file():
            continue
        parsed = _parse_devtools_active_port(active_port_file)
        if parsed is None:
            continue
        port, _ws_path = parsed
        endpoint = _probe_cdp_http_endpoint(
            f"http://127.0.0.1:{port}",
            port=port,
            browser_name=browser_name,
            user_data_dir=str(dir_path),
            source="devtools_active_port",
            timeout=timeout,
        )
        if endpoint is None:
            continue
        key = (endpoint.port, endpoint.browser_ws_url)
        existing = endpoints_by_key.get(key)
        if existing is None:
            endpoints_by_key[key] = endpoint
        elif not existing.user_data_dir and endpoint.user_data_dir:
            endpoints_by_key[key] = DiscoveredCDPEndpoint(
                browser_name=existing.browser_name or endpoint.browser_name,
                port=existing.port,
                http_url=existing.http_url,
                browser_ws_url=existing.browser_ws_url,
                user_data_dir=endpoint.user_data_dir,
                source=existing.source,
                browser_version=existing.browser_version or endpoint.browser_version,
                protocol_version=existing.protocol_version or endpoint.protocol_version,
            )

    result = list(endpoints_by_key.values())
    _emit_cul_decision_effect(
        action="discover_local_cdp_endpoints",
        consumer_id="fractalpus.cul.real_browser_bridge.attach_user_browser",
        activation_mechanism="cdp_endpoint_discovery",
        before=f"probing:{len(candidate_ports)}_ports",
        after=f"discovered:{len(result)}_endpoints",
        receipt_id=f"discover:{len(candidate_ports)}:{len(result)}",
        effective=bool(result),
        detail={"count": len(result)},
    )
    return result


def generate_user_cdp_launch_hint(
    *,
    port: int = 9222,
    browser: str = "chrome",
    platform: str | None = None,
    executable: str | None = None,
    user_data_dir: Path | str | None = None,
) -> str:
    """Return a clean one-line OS-appropriate launch command enabling CDP.

    Always includes an explicit isolated ``--user-data-dir=...`` flag (required
    by Chrome 136+/159 for remote debugging; never points at the stock user profile).
    """
    safe_port = int(port)
    plat = (platform or sys.platform).lower()
    resolved_profile = str(
        Path(user_data_dir)
        if user_data_dir is not None
        else default_swarm_profile_dir(platform=plat)
    )
    profile_arg = f'--user-data-dir="{resolved_profile}"' if any(ch.isspace() for ch in resolved_profile) else f"--user-data-dir={resolved_profile}"
    flags = f"--remote-debugging-port={safe_port} {profile_arg}"

    if executable:
        quoted = f'"{executable}"' if any(ch.isspace() for ch in executable) else executable
        return f"{quoted} {flags}"

    browser_key = (browser or "chrome").strip().lower()
    if plat.startswith("win"):
        if browser_key in ("edge", "msedge"):
            exe = r'"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"'
        elif browser_key == "brave":
            exe = r'"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe"'
        elif browser_key == "chromium":
            exe = "chromium.exe"
        else:
            exe = r'"C:\Program Files\Google\Chrome\Application\chrome.exe"'
        return f"{exe} {flags}"

    if plat == "darwin" or plat.startswith("mac"):
        if browser_key in ("edge", "msedge"):
            app_name = "Microsoft Edge"
        elif browser_key == "brave":
            app_name = "Brave Browser"
        elif browser_key == "chromium":
            app_name = "Chromium"
        else:
            app_name = "Google Chrome"
        return f'open -a "{app_name}" --args {flags}'

    if browser_key in ("edge", "msedge"):
        cmd = "microsoft-edge"
    elif browser_key == "brave":
        cmd = "brave-browser"
    elif browser_key == "chromium":
        cmd = "chromium"
    else:
        cmd = "google-chrome"
    return f"{cmd} {flags}"


class UserBrowserSession:
    """Session attached to a user's running browser with strict user-tab safety.

    Never closes or navigates tabs in :attr:`initial_user_target_ids` and never
    owns or terminates the user browser process (``pid`` is always ``None``).
    """

    def __init__(
        self,
        endpoint: DiscoveredCDPEndpoint,
        initial_user_target_ids: Iterable[str] = (),
        tab_group_name: str = DEFAULT_SWARM_TAB_GROUP_NAME,
        tab_group_color: str = DEFAULT_SWARM_TAB_GROUP_COLOR,
        allowlist: TargetAllowlist | None = None,
        allowed_origins: Iterable[str] = (),
        allow_public_https: bool = False,
        allow_sensitive_cdp: bool = False,
        allow_user_tabs: bool = False,
        transport: CDPTransport | None = None,
        event_handler: Any = None,
        timeout: float = 10.0,
    ) -> None:
        if endpoint.http_url:
            normalized_http, _, _ = _validate_loopback_http_endpoint(endpoint.http_url)
        else:
            normalized_http = ""
        if endpoint.browser_ws_url:
            validated_ws = _validate_loopback_ws_url(endpoint.browser_ws_url)
        else:
            validated_ws = ""

        self.endpoint = endpoint
        self.http_url = normalized_http
        self.browser_ws_url = validated_ws
        self.tab_group_name = tab_group_name
        self.tab_group_color = tab_group_color
        self.initial_user_target_ids: frozenset[str] = frozenset(
            tid_clean
            for tid in initial_user_target_ids
            if (tid_clean := str(tid).strip())
        )
        self.swarm_target_ids: set[str] = set()
        self.swarm_tabs: dict[str, SwarmTabHandle] = {}
        self.pid: int | None = None

        self._allowlist = (
            allowlist
            if allowlist is not None
            else TargetAllowlist(
                allowed_origins=allowed_origins,
                allow_public_https=allow_public_https,
            )
        )
        self._allow_sensitive_cdp = bool(allow_sensitive_cdp)
        self._allow_user_tabs = bool(allow_user_tabs)
        self._transport: CDPTransport | None = transport
        self._event_handler = event_handler
        self._owns_transport = False
        self._channel: CDPChannelManager | None = None
        self._timeout = timeout
        self._swarm_window_id: int | None = None
        self._closed = False

    @property
    def channel(self) -> CDPChannelManager | None:
        """Return the underlying :class:`CDPChannelManager`, if initialized."""
        return self._channel

    def list_targets(self) -> list[dict[str, Any]]:
        """Query ``/json/list`` on the attached user browser endpoint."""
        if not self.http_url:
            raise BridgeError("UserBrowserSession has no HTTP debug URL to list targets")
        normalized_http, _, _ = _validate_loopback_http_endpoint(self.http_url)
        try:
            data = _http_get_json(f"{normalized_http}/json/list", timeout=self._timeout)
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
            raise BridgeError(
                f"Failed to list targets from {normalized_http}/json/list: {exc}",
                details={"http_url": normalized_http},
            ) from exc
        if not isinstance(data, list):
            raise BridgeError(
                f"Unexpected /json/list response payload from {normalized_http}",
                details={"http_url": normalized_http},
            )
        return [item for item in data if isinstance(item, dict)]

    async def _ensure_channel(self, *, timeout: float) -> CDPChannelManager:
        if self._channel is not None:
            return self._channel
        if self._transport is None:
            if not self.browser_ws_url:
                raise BridgeError("UserBrowserSession has no WebSocket URL to open a CDP channel")
            ws_url = _validate_loopback_ws_url(self.browser_ws_url)
            ws_transport = WebSocketCDPTransport(
                ws_url,
                connect_timeout=timeout,
                command_timeout=timeout,
                event_handler=self._event_handler,
            )
            await ws_transport.connect()
            self._transport = ws_transport
            self._owns_transport = True
        self._channel = CDPChannelManager(
            self._transport,
            allowlist=self._allowlist,
            protected_target_ids=self.initial_user_target_ids,
            allow_sensitive_cdp=self._allow_sensitive_cdp,
            allow_user_tabs=self._allow_user_tabs,
        )
        return self._channel

    async def _isolate_swarm_window(
        self,
        channel: CDPChannelManager,
        target_id: str,
        *,
        background: bool,
        timeout: float,
    ) -> int | None:
        window_id: int | None = None
        cmd_timeout = min(timeout, 5.0)
        try:
            win_resp = await channel._send_browser_command(
                "Browser.getWindowForTarget",
                {"targetId": target_id},
                timeout=cmd_timeout,
            )
            result = win_resp.get("result") if isinstance(win_resp, dict) else None
            raw_wid = result.get("windowId") if isinstance(result, dict) else None
            if isinstance(raw_wid, int) and not isinstance(raw_wid, bool):
                window_id = raw_wid
        except Exception as exc:
            logger.debug(
                "Browser.getWindowForTarget unavailable for target %s: %s",
                target_id,
                exc,
            )
            return None

        if background and window_id is not None:
            try:
                await channel._send_browser_command(
                    "Browser.setWindowBounds",
                    {
                        "windowId": window_id,
                        "bounds": {"windowState": "minimized"},
                    },
                    timeout=cmd_timeout,
                )
            except Exception as min_exc:
                logger.debug(
                    "Minimizing swarm window %s failed (%s); attempting offscreen placement",
                    window_id,
                    min_exc,
                )
                try:
                    await channel._send_browser_command(
                        "Browser.setWindowBounds",
                        {
                            "windowId": window_id,
                            "bounds": {
                                "left": -32000,
                                "top": -32000,
                                "width": 1280,
                                "height": 800,
                                "windowState": "normal",
                            },
                        },
                        timeout=cmd_timeout,
                    )
                except Exception as pos_exc:
                    logger.debug(
                        "Offscreen positioning for swarm window %s failed: %s",
                        window_id,
                        pos_exc,
                    )
        return window_id

    async def open_swarm_tab(
        self,
        url: str = "about:blank",
        *,
        origin: str | None = None,
        background: bool = True,
        timeout: float = 15.0,
    ) -> SwarmTabHandle:
        """Open a swarm-owned tab isolated from the user's tabs and windows."""
        refusal_emitted = False
        try:
            channel = await self._ensure_channel(timeout=timeout)
            is_first_tab = self._swarm_window_id is None and not self.swarm_tabs
            tab_session: CDPTabSession = await channel.create_tab(
                url=url,
                origin=origin,
                background=background,
                new_window=is_first_tab,
                timeout=timeout,
            )
            if tab_session.target_id in self.initial_user_target_ids:
                _emit_cul_decision_effect(
                    action="open_swarm_tab",
                    consumer_id="fractalpus.cul.web_swarm",
                    activation_mechanism="swarm_tab_open",
                    before="tab_open:requested",
                    after="tab_open:refused_user_target",
                    receipt_id=f"open_tab:refused:{tab_session.target_id}",
                    effective=False,
                    detail={"target_id": tab_session.target_id, "reason": "user_target_protected"},
                )
                refusal_emitted = True
                raise BridgeError(
                    f"Refusing to adopt pre-existing user target {tab_session.target_id!r} as a swarm tab",
                    details={"target_id": tab_session.target_id},
                )

            window_id = self._swarm_window_id
            if is_first_tab:
                window_id = await self._isolate_swarm_window(
                    channel,
                    tab_session.target_id,
                    background=background,
                    timeout=timeout,
                )
                if window_id is not None:
                    self._swarm_window_id = window_id

            resolved_origin = tab_session.origin or (
                _normalize_origin(origin)
                if origin
                else ("" if url.strip().lower() == "about:blank" else _normalize_origin(url))
            )
            handle = SwarmTabHandle(
                target_id=tab_session.target_id,
                session_id=tab_session.session_id,
                url=tab_session.url or url,
                origin=resolved_origin,
                tab_group_name=self.tab_group_name,
                tab_group_color=self.tab_group_color,
                window_id=window_id,
                managed_by_swarm=True,
            )
            self.swarm_target_ids.add(handle.target_id)
            self.swarm_tabs[handle.target_id] = handle
        except Exception as exc:
            if not refusal_emitted:
                _emit_cul_decision_effect(
                    action="open_swarm_tab",
                    consumer_id="fractalpus.cul.web_swarm",
                    activation_mechanism="swarm_tab_open",
                    before="tab_open:requested",
                    after=f"tab_open:error:{type(exc).__name__}",
                    receipt_id=f"open_tab:error:{type(exc).__name__}",
                    effective=False,
                    crash_count=1,
                    detail={"error_type": type(exc).__name__},
                )
            raise
        _emit_cul_decision_effect(
            action="open_swarm_tab",
            consumer_id="fractalpus.cul.web_swarm",
            activation_mechanism="swarm_tab_open",
            before="tab_open:requested",
            after=f"tab_open:{handle.target_id}",
            receipt_id=f"open_tab:{handle.target_id}",
            effective=True,
            detail={"target_id": handle.target_id, "window_id": window_id},
        )
        return handle

    async def close_swarm_tabs(
        self,
        *,
        preserve_target_ids: Iterable[str] = (),
        timeout: float = 5.0,
    ) -> list[str]:
        """Close strictly swarm-owned tabs while never touching initial user tabs.

        Any target ID listed in *preserve_target_ids* is left open and retained in
        :attr:`swarm_target_ids` and :attr:`swarm_tabs`.
        """
        try:
            preserved = {
                tid_clean
                for tid in preserve_target_ids
                if (tid_clean := str(tid).strip())
            }
            safe_target_ids = sorted(self.swarm_target_ids - self.initial_user_target_ids - preserved)
            closed_ids: list[str] = []
            failed_ids: list[str] = []
            for target_id in safe_target_ids:
                handle = self.swarm_tabs.get(target_id)
                if self._channel is not None:
                    try:
                        if handle is not None:
                            await self._channel.close_tab(handle.session_id, timeout=timeout)
                        else:
                            await self._channel._send_browser_command(
                                "Target.closeTarget",
                                {"targetId": target_id},
                                timeout=timeout,
                            )
                    except Exception as exc:
                        failed_ids.append(target_id)
                        logger.debug(
                            "Best-effort close for swarm target %s failed: %s",
                            target_id,
                            redact_cdp_tokens(str(exc)),
                        )
                        continue
                self.swarm_tabs.pop(target_id, None)
                self.swarm_target_ids.discard(target_id)
                closed_ids.append(target_id)
            if not (self.swarm_target_ids - self.initial_user_target_ids):
                self._swarm_window_id = None
        except Exception as exc:
            _emit_cul_decision_effect(
                action="close_swarm_tabs",
                consumer_id="fractalpus.cul.web_swarm",
                activation_mechanism="swarm_tab_close",
                before=f"tabs_open:{len(self.swarm_target_ids)}",
                after=f"tabs_close:error:{type(exc).__name__}",
                receipt_id=f"close_tabs:error:{type(exc).__name__}",
                effective=False,
                crash_count=1,
                detail={"error_type": type(exc).__name__},
            )
            raise
        close_effective = bool(closed_ids) and not failed_ids
        _emit_cul_decision_effect(
            action="close_swarm_tabs",
            consumer_id="fractalpus.cul.web_swarm",
            activation_mechanism="swarm_tab_close",
            before=f"tabs_targeted:{len(safe_target_ids)}",
            after=f"tabs_closed:{len(closed_ids)}",
            receipt_id=f"close_tabs:{len(closed_ids)}",
            effective=close_effective,
            detail={
                "closed_count": len(closed_ids),
                "failed_count": len(failed_ids),
                "preserved_count": len(preserved),
            },
        )
        return closed_ids

    async def close(self, *, timeout: float = 5.0) -> None:
        """Close swarm-owned tabs and owned transport without touching the user browser."""
        if self._closed:
            return
        self._closed = True
        try:
            await self.close_swarm_tabs(timeout=timeout)
        finally:
            if self._owns_transport and self._transport is not None:
                close_fn = getattr(self._transport, "close", None)
                if callable(close_fn):
                    try:
                        await close_fn()
                    except Exception as exc:
                        logger.debug("Error closing owned WebSocket CDP transport: %s", exc)

    def info(self) -> BridgeAttachResult:
        """Return structured metadata describing this attached user browser session."""
        return BridgeAttachResult(
            mode="attach_user",
            http_url=self.http_url,
            browser_ws_url=self.browser_ws_url,
            browser_name=self.endpoint.browser_name,
            profile_dir=self.endpoint.user_data_dir,
            tab_group_name=self.tab_group_name,
            tab_group_color=self.tab_group_color,
            pid=None,
            user_tabs_preserved=len(self.initial_user_target_ids),
            launch_hint="",
        )

    async def __aenter__(self) -> UserBrowserSession:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()


def attach_user_browser(
    *,
    port: int | None = None,
    cdp_url: str | None = None,
    tab_group_name: str = DEFAULT_SWARM_TAB_GROUP_NAME,
    tab_group_color: str = DEFAULT_SWARM_TAB_GROUP_COLOR,
    allowlist: TargetAllowlist | None = None,
    allowed_origins: Iterable[str] = (),
    allow_public_https: bool = False,
    allow_live_browser_attach: bool = False,
    timeout: float = 2.0,
) -> UserBrowserSession:
    """Attach to a live local user browser over loopback CDP.

    Requires explicit ``allow_live_browser_attach=True`` opt-in to comply with
    the Chrome 159 live-profile privacy rail.
    """
    if not allow_live_browser_attach:
        _emit_cul_decision_effect(
            action="attach_user_browser",
            consumer_id="fractalpus.cul.web_swarm",
            activation_mechanism="attach_user_browser",
            before="attach:requested",
            after="attach:denied_opt_in_required",
            receipt_id="attach:opt_in_required",
            effective=False,
            detail={"reason": "LIVE_BROWSER_ATTACH_OPT_IN_REQUIRED"},
        )
        raise PermissionDeniedError(
            "Live browser profile attach requires explicit allow_live_browser_attach=True / --allow-live-browser-attach opt-in",
            code="LIVE_BROWSER_ATTACH_OPT_IN_REQUIRED",
            details={"code": "LIVE_BROWSER_ATTACH_OPT_IN_REQUIRED"},
        )
    endpoint: DiscoveredCDPEndpoint | None = None
    hint_port = port if port is not None else 9222

    if cdp_url is not None:
        try:
            normalized_http, parsed_port, _ = _validate_loopback_http_endpoint(cdp_url)
            hint_port = parsed_port
            endpoint = _probe_cdp_http_endpoint(
                normalized_http,
                port=parsed_port,
                source="explicit_url",
                timeout=timeout,
                raise_on_blocked_ws=True,
            )
        except BlockedOriginError:
            _emit_cul_decision_effect(
                action="attach_user_browser",
                consumer_id="fractalpus.cul.web_swarm",
                activation_mechanism="attach_user_browser",
                before="attach:explicit_cdp_url",
                after="attach:blocked_origin",
                receipt_id=f"attach:blocked:{hint_port}",
                effective=False,
                crash_count=1,
                detail={"reason": "BlockedOriginError"},
            )
            raise
        if endpoint is None:
            hint = generate_user_cdp_launch_hint(port=hint_port)
            _emit_cul_decision_effect(
                action="attach_user_browser",
                consumer_id="fractalpus.cul.web_swarm",
                activation_mechanism="attach_user_browser",
                before="attach:explicit_cdp_url",
                after="attach:no_endpoint",
                receipt_id=f"attach:no_endpoint:{hint_port}",
                effective=False,
                detail={"port": hint_port, "reason": "no_endpoint"},
            )
            raise BridgeError(
                f"No live CDP endpoint reachable at {normalized_http}. "
                f"Start your browser with:\n  {hint}",
                details={"cdp_url": normalized_http, "port": hint_port, "launch_hint": hint},
            )
    else:
        if port is not None:
            discovered = discover_local_cdp_endpoints(
                ports=(port,),
                user_data_dirs=(),
                timeout=timeout,
            )
        else:
            discovered = discover_local_cdp_endpoints(timeout=timeout)
        if not discovered:
            hint = generate_user_cdp_launch_hint(port=hint_port)
            _emit_cul_decision_effect(
                action="attach_user_browser",
                consumer_id="fractalpus.cul.web_swarm",
                activation_mechanism="attach_user_browser",
                before="attach:auto_discover",
                after="attach:no_endpoint",
                receipt_id=f"attach:no_endpoint:{hint_port}",
                effective=False,
                detail={"port": hint_port, "reason": "no_endpoint"},
            )
            raise BridgeError(
                f"No live local CDP browser endpoint found. "
                f"Start your browser with:\n  {hint}",
                details={"port": hint_port, "launch_hint": hint},
            )
        endpoint = discovered[0]

    try:
        raw_targets = _http_get_json(f"{endpoint.http_url}/json/list", timeout=timeout)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
        _emit_cul_decision_effect(
            action="attach_user_browser",
            consumer_id="fractalpus.cul.web_swarm",
            activation_mechanism="attach_user_browser",
            before="attach:snapshot_tabs",
            after="attach:json_list_failed",
            receipt_id=f"attach:json_list_failed:{endpoint.port}",
            effective=False,
            crash_count=1,
            detail={"port": endpoint.port, "reason": "json_list_failed"},
        )
        raise BridgeError(
            f"Connected to {endpoint.http_url} but failed to snapshot user tabs from /json/list: {redact_cdp_tokens(str(exc))}",
            details={"http_url": endpoint.http_url},
        ) from exc
    if not isinstance(raw_targets, list):
        _emit_cul_decision_effect(
            action="attach_user_browser",
            consumer_id="fractalpus.cul.web_swarm",
            activation_mechanism="attach_user_browser",
            before="attach:snapshot_tabs",
            after="attach:invalid_json_list",
            receipt_id=f"attach:invalid_json_list:{endpoint.port}",
            effective=False,
            detail={"port": endpoint.port, "reason": "invalid_json_list"},
        )
        raise BridgeError(
            f"Unexpected /json/list response from {endpoint.http_url}",
            details={"http_url": endpoint.http_url},
        )
    initial_user_target_ids = frozenset(
        tid_clean
        for item in raw_targets
        if isinstance(item, dict) and (tid_clean := str(item.get("id") or "").strip())
    )
    session = UserBrowserSession(
        endpoint=endpoint,
        initial_user_target_ids=initial_user_target_ids,
        tab_group_name=tab_group_name,
        tab_group_color=tab_group_color,
        allowlist=allowlist,
        allowed_origins=allowed_origins,
        allow_public_https=allow_public_https,
        timeout=max(timeout, 10.0),
    )
    _emit_cul_decision_effect(
        action="attach_user_browser",
        consumer_id="fractalpus.cul.web_swarm",
        activation_mechanism="attach_user_browser",
        before="attach:requested",
        after=f"attached:{endpoint.browser_name}:{endpoint.port}",
        receipt_id=f"attach:{endpoint.port}:{len(initial_user_target_ids)}",
        effective=True,
        detail={
            "browser_name": endpoint.browser_name,
            "port": endpoint.port,
            "user_tabs_preserved": len(initial_user_target_ids),
        },
    )
    return session


def default_swarm_profile_dir(platform: str | None = None) -> Path:
    """Return the persistent user-data directory path for Mode 2 swarm browsers."""
    override = os.environ.get("FRACTALPUS_BROWSER_PROFILE_DIR", "").strip()
    if override:
        return Path(override)
    plat = (platform or sys.platform).lower()
    if plat.startswith("win"):
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "fractalpus" / "browser-profile"
    base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / "fractalpus" / "browser-profile"


class PersistentSwarmBrowser:
    """Real headed Chromium-family browser backed by a persistent profile directory.

    Never passes ``--headless``, ``--headless=new``, ``--disable-extensions``,
    or ``--disable-gpu`` by default, and always preserves :attr:`profile_dir` on
    :meth:`close`.
    """

    def __init__(
        self,
        profile_dir: Path | str | None = None,
        executable: str | None = None,
        *,
        visible: bool = False,
        offscreen: bool = True,
        window_position: tuple[int, int] | None = None,
        window_size: tuple[int, int] = (1280, 800),
        disk_cache_size_bytes: int = DEFAULT_DISK_CACHE_SIZE_BYTES,
        startup_timeout: float = 15.0,
        extra_args: Sequence[str] = (),
    ) -> None:
        exe = executable or find_chromium_executable()
        if not exe:
            raise BridgeError("No Chromium/Chrome/Edge executable found on this host")

        self._executable = exe
        self.browser_name = _infer_browser_name_from_executable(exe)
        self.profile_dir = Path(profile_dir) if profile_dir is not None else default_swarm_profile_dir()
        self.user_data_dir = self.profile_dir
        self.profile_dir.mkdir(parents=True, exist_ok=True)

        self.visible = bool(visible)
        self.offscreen = bool(offscreen)
        self._window_position = window_position
        self._window_size = (int(window_size[0]), int(window_size[1]))
        self._disk_cache_size_bytes = int(disk_cache_size_bytes)
        self._startup_timeout = startup_timeout
        self._extra_args = tuple(extra_args)

        self._proc: subprocess.Popen[str] | None = None
        self._profile_lock: ProfileDirectoryLock | None = None
        self._job_object: WindowsJobObject | None = None
        self.pid: int | None = None
        self.port: int | None = None
        self.debug_url: str = ""
        self.http_url: str = ""
        self.browser_ws_url: str = ""
        self.launch_args: tuple[str, ...] = ()
        self._stderr_lines: list[str] = []
        self._stderr_lock = threading.Lock()
        self._stderr_thread: threading.Thread | None = None
        self._closed = False

        try:
            self._start()
        except Exception:
            self.close()
            raise

    def _build_launch_args(self) -> list[str]:
        width, height = self._window_size
        args = [
            self._executable,
            f"--user-data-dir={self.profile_dir}",
            f"--disk-cache-size={self._disk_cache_size_bytes}",
            "--remote-debugging-port=0",
            "--no-first-run",
            "--no-default-browser-check",
            *CHROMIUM_ANTI_THROTTLING_FLAGS,
            f"--window-size={width},{height}",
        ]
        if self.visible:
            if self._window_position is not None:
                x, y = self._window_position
                args.append(f"--window-position={int(x)},{int(y)}")
        elif self.offscreen:
            pos = self._window_position if self._window_position is not None else (-32000, -32000)
            args.append(f"--window-position={int(pos[0])},{int(pos[1])}")
        elif self._window_position is not None:
            x, y = self._window_position
            args.append(f"--window-position={int(x)},{int(y)}")

        if sys.platform.startswith("linux"):
            args.extend(("--no-sandbox", "--disable-dev-shm-usage"))

        args.extend(self._extra_args)
        args.append("about:blank")
        return args

    def _read_stderr(self, stream: Any) -> None:
        try:
            for line in iter(stream.readline, ""):
                with self._stderr_lock:
                    self._stderr_lines.append(line)
        except Exception as exc:
            logger.debug("PersistentSwarmBrowser stderr reader stopped: %s", exc)

    def _discover_port(self) -> int | None:
        active_port_file = self.profile_dir / "DevToolsActivePort"
        if active_port_file.is_file():
            parsed = _parse_devtools_active_port(active_port_file)
            if parsed is not None:
                return parsed[0]
        with self._stderr_lock:
            for line in self._stderr_lines:
                match = _DEVTOOLS_WS_RE.search(line)
                if match:
                    return int(match.group(2))
        return None

    def _start(self) -> None:
        lock = ProfileDirectoryLock(self.profile_dir)
        lock.acquire()
        self._profile_lock = lock
        lock.unlink_stale_devtools_active_port()

        args = self._build_launch_args()
        self.launch_args = tuple(args)
        popen_kwargs: dict[str, Any] = {}
        if (
            sys.platform == "win32"
            and not self.visible
            and self.offscreen
            and hasattr(subprocess, "STARTUPINFO")
        ):
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = 4  # SW_SHOWNOACTIVATE
            popen_kwargs["startupinfo"] = startupinfo
        self._proc = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **popen_kwargs,
        )
        self.pid = self._proc.pid
        _register_browser_pid(self.pid, executable=self._executable)
        try:
            job = WindowsJobObject()
            job.assign_process(self._proc)
            self._job_object = job
        except Exception as exc:
            logger.debug("WindowsJobObject attachment skipped/failed: %s", redact_cdp_tokens(str(exc)))
        if self._proc.stderr is not None:
            self._stderr_thread = threading.Thread(
                target=self._read_stderr,
                args=(self._proc.stderr,),
                daemon=True,
            )
            self._stderr_thread.start()

        deadline = time.monotonic() + self._startup_timeout
        last_error = ""
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                with self._stderr_lock:
                    tail = "".join(self._stderr_lines[-20:])
                _emit_cul_decision_effect(
                    action="persistent_browser_start",
                    consumer_id="fractalpus.cul.web_swarm",
                    activation_mechanism="persistent_browser_start",
                    before="browser_start:launching",
                    after=f"browser_start:exited_{self._proc.returncode}",
                    receipt_id=f"start:exited:{self.pid}",
                    effective=False,
                    detail={"returncode": self._proc.returncode, "reason": "early_exit"},
                )
                raise BridgeError(
                    f"Persistent swarm browser exited early with code {self._proc.returncode}: {tail.strip()}"
                )
            port = self._discover_port()
            if port is not None:
                self.port = port
                debug_url = f"http://127.0.0.1:{port}"
                self.debug_url = debug_url
                self.http_url = debug_url
                try:
                    version = _http_get_json(f"{debug_url}/json/version", timeout=2.0)
                    if isinstance(version, dict):
                        ws_raw = version.get("webSocketDebuggerUrl")
                        if isinstance(ws_raw, str) and ws_raw.strip():
                            self.browser_ws_url = _validate_loopback_ws_url(ws_raw)
                            self.browser_name = _infer_browser_name(
                                version,
                                fallback=self.browser_name,
                            )
                            _emit_cul_decision_effect(
                                action="persistent_browser_start",
                                consumer_id="fractalpus.cul.web_swarm",
                                activation_mechanism="persistent_browser_start",
                                before="browser_start:launching",
                                after=f"browser_start:cdp_ready:{self.port}",
                                receipt_id=f"start:{self.pid}:{self.port}",
                                effective=True,
                                detail={"port": self.port, "browser_name": self.browser_name},
                            )
                            return
                except BlockedOriginError:
                    _emit_cul_decision_effect(
                        action="persistent_browser_start",
                        consumer_id="fractalpus.cul.web_swarm",
                        activation_mechanism="persistent_browser_start",
                        before="browser_start:ws_validate",
                        after="browser_start:blocked_origin",
                        receipt_id=f"start:blocked:{self.pid}",
                        effective=False,
                        crash_count=1,
                        detail={"reason": "BlockedOriginError"},
                    )
                    raise
                except (
                    urllib.error.URLError,
                    TimeoutError,
                    OSError,
                    json.JSONDecodeError,
                    ValueError,
                ) as exc:
                    last_error = str(exc)
            time.sleep(0.05)

        _emit_cul_decision_effect(
            action="persistent_browser_start",
            consumer_id="fractalpus.cul.web_swarm",
            activation_mechanism="persistent_browser_start",
            before="browser_start:waiting_cdp",
            after="browser_start:timeout",
            receipt_id=f"start:timeout:{self.pid}",
            effective=False,
            detail={"timeout_s": self._startup_timeout, "reason": "startup_timeout"},
        )
        raise BridgeError(
            f"Persistent swarm browser did not expose CDP endpoint within {self._startup_timeout}s"
            + (f" ({last_error})" if last_error else "")
        )

    def list_targets(self) -> list[dict[str, Any]]:
        """List CDP targets exposed by ``/json/list``."""
        try:
            data = _http_get_json(f"{self.http_url}/json/list", timeout=2.0)
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
            raise BridgeError(
                f"Failed to list targets from {self.http_url}/json/list: {exc}",
                details={"http_url": self.http_url},
            ) from exc
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    def new_target(self, url: str = "about:blank") -> dict[str, Any]:
        """Open a new browser tab via ``PUT /json/new``."""
        encoded = urllib.parse.quote(url, safe="")
        try:
            data = _http_get_json(f"{self.http_url}/json/new?{encoded}", method="PUT", timeout=5.0)
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
            _emit_cul_decision_effect(
                action="persistent_browser_new_target",
                consumer_id="fractalpus.cul.web_swarm",
                activation_mechanism="persistent_browser_new_target",
                before="new_target:requested",
                after=f"new_target:error:{type(exc).__name__}",
                receipt_id=f"new_target:error:{self.port}",
                effective=False,
                crash_count=1,
                detail={"error_type": type(exc).__name__},
            )
            raise BridgeError(
                f"Failed to create target via {self.http_url}/json/new: {exc}",
                details={"http_url": self.http_url, "url": url},
            ) from exc
        if not isinstance(data, dict):
            _emit_cul_decision_effect(
                action="persistent_browser_new_target",
                consumer_id="fractalpus.cul.web_swarm",
                activation_mechanism="persistent_browser_new_target",
                before="new_target:requested",
                after="new_target:invalid_response",
                receipt_id=f"new_target:invalid:{self.port}",
                effective=False,
                detail={"reason": "invalid_response"},
            )
            raise BridgeError(f"Unexpected /json/new response: {data!r}")
        tid = str(data.get("id") or "")
        _emit_cul_decision_effect(
            action="persistent_browser_new_target",
            consumer_id="fractalpus.cul.web_swarm",
            activation_mechanism="persistent_browser_new_target",
            before="new_target:requested",
            after=f"new_target:created:{tid or 'unknown'}",
            receipt_id=f"new_target:{tid or self.port}",
            effective=True,
            detail={"target_id": tid},
        )
        return data

    def info(self) -> BridgeAttachResult:
        """Return structured metadata describing this persistent swarm browser."""
        return BridgeAttachResult(
            mode="persistent_profile",
            http_url=self.http_url,
            browser_ws_url=self.browser_ws_url,
            browser_name=self.browser_name,
            profile_dir=str(self.profile_dir),
            tab_group_name=DEFAULT_SWARM_TAB_GROUP_NAME,
            tab_group_color=DEFAULT_SWARM_TAB_GROUP_COLOR,
            pid=self.pid,
            user_tabs_preserved=0,
            launch_hint="",
        )

    def close(self) -> None:
        """Terminate the browser subprocess while preserving :attr:`profile_dir`."""
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        errors: list[str] = []
        if self._job_object is not None:
            try:
                self._job_object.terminate()
            except Exception as exc:
                errors.append(f"job object terminate failed: {exc}")
            try:
                self._job_object.close()
            except Exception as exc:
                logger.debug("Failed closing WindowsJobObject: %s", redact_cdp_tokens(str(exc)))
            self._job_object = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=3.0)
                except Exception as exc:
                    errors.append(f"kill failed: {exc}")
            except Exception as exc:
                errors.append(f"terminate failed: {exc}")
        if proc is not None and proc.poll() is None:
            errors.append(f"persistent swarm browser PID {self.pid} still running after close")
        if proc is not None and proc.stderr is not None:
            try:
                proc.stderr.close()
            except Exception as exc:
                logger.debug("Failed closing persistent swarm browser stderr stream: %s", exc)
        if self.pid is not None:
            _unregister_browser_pid(self.pid)
        if self._profile_lock is not None:
            try:
                self._profile_lock.release()
            except Exception as exc:
                logger.debug("Failed releasing ProfileDirectoryLock: %s", redact_cdp_tokens(str(exc)))
            self._profile_lock = None
        if errors:
            _emit_cul_decision_effect(
                action="persistent_browser_close",
                consumer_id="fractalpus.cul.web_swarm",
                activation_mechanism="persistent_browser_close",
                before=f"browser_close:pid_{self.pid}",
                after=f"browser_close:errors_{len(errors)}",
                receipt_id=f"close:error:{self.pid}",
                effective=False,
                detail={"error_count": len(errors)},
            )
            raise BridgeError("; ".join(errors))
        _emit_cul_decision_effect(
            action="persistent_browser_close",
            consumer_id="fractalpus.cul.web_swarm",
            activation_mechanism="persistent_browser_close",
            before=f"browser_close:pid_{self.pid}",
            after="browser_close:closed_clean",
            receipt_id=f"close:ok:{self.pid}",
            effective=True,
            detail={"pid": self.pid},
        )

    def __enter__(self) -> PersistentSwarmBrowser:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def acquire_real_browser(
    *,
    mode: str = "persistent_profile",
    allow_live_browser_attach: bool = False,
    port: int | None = None,
    cdp_url: str | None = None,
    profile_dir: Path | str | None = None,
    visible: bool = False,
    offscreen: bool = True,
    allowlist: TargetAllowlist | None = None,
    allowed_origins: Iterable[str] = (),
    allow_public_https: bool = False,
    executable: str | None = None,
    disk_cache_size_bytes: int = DEFAULT_DISK_CACHE_SIZE_BYTES,
    timeout: float = 15.0,
) -> UserBrowserSession | PersistentSwarmBrowser:
    """Acquire a real browser in ``persistent_profile``, ``attach``, or ``auto`` mode.

    Defaults to ``persistent_profile`` so live user browser profiles are never
    probed or attached without explicit ``allow_live_browser_attach=True`` opt-in.
    """
    normalized_mode = (mode or "").strip().lower()
    try:
        session: UserBrowserSession | PersistentSwarmBrowser
        if normalized_mode in ("attach", "attach_user"):
            if not allow_live_browser_attach:
                raise PermissionDeniedError(
                    "Live browser profile attach requires explicit allow_live_browser_attach=True / --allow-live-browser-attach opt-in",
                    code="LIVE_BROWSER_ATTACH_OPT_IN_REQUIRED",
                    details={"code": "LIVE_BROWSER_ATTACH_OPT_IN_REQUIRED", "mode": normalized_mode},
                )
            session = attach_user_browser(
                port=port,
                cdp_url=cdp_url,
                allowlist=allowlist,
                allowed_origins=allowed_origins,
                allow_public_https=allow_public_https,
                allow_live_browser_attach=True,
                timeout=timeout,
            )
        elif normalized_mode in ("persistent_profile", "persistent", "profile"):
            session = PersistentSwarmBrowser(
                profile_dir=profile_dir,
                executable=executable,
                visible=visible,
                offscreen=offscreen,
                disk_cache_size_bytes=disk_cache_size_bytes,
                startup_timeout=timeout,
            )
        elif normalized_mode == "auto":
            if not allow_live_browser_attach:
                session = PersistentSwarmBrowser(
                    profile_dir=profile_dir,
                    executable=executable,
                    visible=visible,
                    offscreen=offscreen,
                    disk_cache_size_bytes=disk_cache_size_bytes,
                    startup_timeout=timeout,
                )
            else:
                probe_timeout = min(timeout, 2.0) if timeout > 0 else 2.0
                try:
                    session = attach_user_browser(
                        port=port,
                        cdp_url=cdp_url,
                        allowlist=allowlist,
                        allowed_origins=allowed_origins,
                        allow_public_https=allow_public_https,
                        allow_live_browser_attach=True,
                        timeout=probe_timeout,
                    )
                except BlockedOriginError:
                    raise
                except BridgeError as exc:
                    logger.debug(
                        "No attachable local user browser found (%s); falling back to persistent profile",
                        redact_cdp_tokens(str(exc)),
                    )
                    session = PersistentSwarmBrowser(
                        profile_dir=profile_dir,
                        executable=executable,
                        visible=visible,
                        offscreen=offscreen,
                        disk_cache_size_bytes=disk_cache_size_bytes,
                        startup_timeout=timeout,
                    )
        else:
            raise ValueError(
                f"Unsupported real browser mode {mode!r}; expected 'persistent_profile', 'persistent', 'profile', 'attach', 'attach_user', or 'auto'"
            )
    except (PermissionDeniedError, BlockedOriginError, BridgeError, ValueError) as exc:
        _emit_cul_decision_effect(
            action="acquire_real_browser",
            consumer_id="fractalpus.cul.web_swarm",
            activation_mechanism="acquire_real_browser",
            before=f"acquire:mode_{normalized_mode or 'empty'}",
            after=f"acquire:error:{type(exc).__name__}",
            receipt_id=f"acquire:error:{normalized_mode or 'empty'}:{type(exc).__name__}",
            effective=False,
            crash_count=1,
            detail={"mode": normalized_mode, "error_type": type(exc).__name__},
        )
        raise
    _emit_cul_decision_effect(
        action="acquire_real_browser",
        consumer_id="fractalpus.cul.web_swarm",
        activation_mechanism="acquire_real_browser",
        before=f"acquire:mode_{normalized_mode}",
        after=f"acquire:ready:{type(session).__name__}",
        receipt_id=f"acquire:ok:{normalized_mode}:{type(session).__name__}",
        effective=True,
        detail={"mode": normalized_mode, "result_type": type(session).__name__},
    )
    return session


__all__ = [
    "BridgeAttachResult",
    "CHROMIUM_ANTI_THROTTLING_FLAGS",
    "DEFAULT_CDP_PORTS",
    "DEFAULT_DISK_CACHE_SIZE_BYTES",
    "DEFAULT_SWARM_TAB_GROUP_COLOR",
    "DEFAULT_SWARM_TAB_GROUP_NAME",
    "DiscoveredCDPEndpoint",
    "PROFILE_LOCK_FILENAME",
    "PersistentSwarmBrowser",
    "ProfileDirectoryLock",
    "SwarmTabHandle",
    "UserBrowserSession",
    "WindowsJobObject",
    "acquire_real_browser",
    "attach_user_browser",
    "default_swarm_profile_dir",
    "discover_local_cdp_endpoints",
    "generate_user_cdp_launch_hint",
    "get_candidate_user_data_dirs",
    "redact_cdp_tokens",
    "redact_cdp_value",
]
