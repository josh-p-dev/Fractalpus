"""Dual-mode real-browser bridge for Fractalpus CDP swarms.

Supports ``attach_user`` (loopback attach preserving user tabs) and
``persistent_profile`` (headed Chromium backed by a persistent profile dir).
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
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fractalpus.ghost_hands.cdp_channel import (
    CDPChannelManager,
    CDPTabSession,
    CDPTransport,
    CHROMIUM_ANTI_THROTTLING_FLAGS,
    DEFAULT_DISK_CACHE_SIZE_BYTES,
    PROFILE_LOCK_FILENAME,
    PersistentCDPPool,
    ProfileDirectoryLock,
    TargetAllowlist,
    WebSocketCDPTransport,
    WindowsJobObject,
    _DEVTOOLS_WS_RE,
    _normalize_origin,
    _register_browser_pid,
    _unregister_browser_pid,
    find_chromium_executable,
    get_persistent_cdp_pool,
    redact_cdp_tokens,
    redact_cdp_value,
)
from fractalpus.ghost_hands.errors import BlockedOriginError, BridgeError, PermissionDeniedError

logger = logging.getLogger(__name__)

DEFAULT_SWARM_TAB_GROUP_NAME = "Fractalpus Swarm"
DEFAULT_SWARM_TAB_GROUP_COLOR = "purple"
DEFAULT_CDP_PORTS: tuple[int, ...] = (9222, 9223, 9224, 9229)

_CREATE_NO_WINDOW: int = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_NET_ERRORS = (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError)
_BROWSER_TOKENS: tuple[tuple[str, str], ...] = (
    ("edg", "edge"), ("brave", "brave"), ("chrome", "chrome"), ("chromium", "chromium"),
)
_USER_DATA_DIRS: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "win": (
        ("chrome", ("Google", "Chrome", "User Data")),
        ("edge", ("Microsoft", "Edge", "User Data")),
        ("brave", ("BraveSoftware", "Brave-Browser", "User Data")),
        ("chromium", ("Chromium", "User Data")),
    ),
    "mac": (
        ("chrome", ("Google", "Chrome")),
        ("edge", ("Microsoft Edge",)),
        ("brave", ("BraveSoftware", "Brave-Browser")),
        ("chromium", ("Chromium",)),
    ),
    "linux": (
        ("chrome", ("google-chrome",)),
        ("edge", ("microsoft-edge",)),
        ("brave", ("BraveSoftware", "Brave-Browser")),
        ("chromium", ("chromium",)),
    ),
}
_LAUNCH_CMDS: dict[str, dict[str, str]] = {
    "win": {
        "edge": r'"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"',
        "brave": r'"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe"',
        "chromium": "chromium.exe",
        "chrome": r'"C:\Program Files\Google\Chrome\Application\chrome.exe"',
    },
    "mac": {
        "edge": "Microsoft Edge", "brave": "Brave Browser",
        "chromium": "Chromium", "chrome": "Google Chrome",
    },
    "linux": {
        "edge": "microsoft-edge", "brave": "brave-browser",
        "chromium": "chromium", "chrome": "google-chrome",
    },
}


def _platform_key(platform: str | None = None) -> str:
    plat = (platform or sys.platform).lower()
    if plat.startswith("win"):
        return "win"
    return "mac" if (plat == "darwin" or plat.startswith("mac")) else "linux"


def _emit_cul_decision_effect(**kwargs: Any) -> dict[str, Any] | None:
    from fractalpus.ghost_hands.browser_executor import emit_cul_decision_effect

    return emit_cul_decision_effect("fractalpus.ghost_hands.real_browser_bridge", **kwargs)


def _emit_effect(
    action: str, before: str, after: str, receipt_id: str, *,
    consumer_id: str = "fractalpus.ghost_hands.web_swarm", effective: bool = True,
    crash_count: int = 0, mechanism: str | None = None, detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    kwargs: dict[str, Any] = {
        "action": action, "consumer_id": consumer_id, "activation_mechanism": mechanism or action,
        "before": before, "after": after, "receipt_id": receipt_id, "effective": effective,
    }
    if crash_count:
        kwargs["crash_count"] = crash_count
    if detail is not None:
        kwargs["detail"] = detail
    return _emit_cul_decision_effect(**kwargs)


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
        data = asdict(self)
        if redact and data.get("browser_ws_url"):
            data["browser_ws_url"] = redact_cdp_tokens(data["browser_ws_url"])
        return data


def _validate_loopback_url(
    url: str, *, schemes: tuple[str, ...], label: str, detail_key: str,
    redact: bool = False, host_prefix: str = "CDP attachment",
) -> tuple[str, Any, str]:
    raw = (url or "").strip()
    display = redact_cdp_tokens(raw) if redact else raw
    parsed = urlparse(raw)
    if parsed.scheme not in schemes:
        raise BlockedOriginError(f"Unsupported {label} URL scheme: {parsed.scheme!r}", details={detail_key: display})
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise BlockedOriginError(
            f"{host_prefix} is restricted to loopback hosts {sorted(_LOOPBACK_HOSTS)}, got {host!r}",
            details={detail_key: display, "host": host},
        )
    return raw, parsed, host


def _validate_loopback_http_endpoint(url: str) -> tuple[str, int, str]:
    """Validate loopback ``http``/``https`` CDP URL; return ``(normalized, port, host)``."""
    raw, parsed, host = _validate_loopback_url(
        url, schemes=("http", "https"), label="CDP HTTP", detail_key="url", host_prefix="CDP attachment"
    )
    default_port = 443 if parsed.scheme == "https" else 80
    try:
        port = int(parsed.port or default_port)
    except ValueError as exc:
        raise BlockedOriginError(f"Invalid port in CDP HTTP URL: {raw!r}", details={"url": raw}) from exc
    if not (1 <= port <= 65535):
        raise BlockedOriginError(f"CDP port out of valid range (1..65535): {port}", details={"url": raw, "port": port})
    host_display = f"[{host}]" if ":" in host else host
    return f"{parsed.scheme.lower()}://{host_display}:{port}{parsed.path.rstrip('/')}", port, host


def _validate_loopback_ws_url(ws_url: str) -> str:
    """Validate loopback ``ws``/``wss`` URL and return the stripped URL."""
    raw, _, _ = _validate_loopback_url(
        ws_url, schemes=("ws", "wss"), label="CDP WebSocket", detail_key="ws_url",
        redact=True, host_prefix="CDP WebSocket URL",
    )
    return raw


def _http_get_json(url: str, *, method: str = "GET", timeout: float = 2.0) -> Any:
    """Issue a JSON HTTP request against a validated loopback CDP endpoint."""
    with urllib.request.urlopen(urllib.request.Request(url, method=method), timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _infer_browser_name(version_info: dict[str, Any], fallback: str = "chromium") -> str:
    browser_field = str(version_info.get("Browser") or "").lower()
    for token, name in _BROWSER_TOKENS:
        if token in browser_field:
            return name
    return fallback


def _infer_browser_name_from_executable(executable: str) -> str:
    lower = executable.lower()
    if "msedge" in lower or "edge" in lower:
        return "edge"
    if "brave" in lower:
        return "brave"
    return "chrome" if ("chrome" in lower and "chromium" not in lower) else "chromium"


def get_candidate_user_data_dirs(platform: str | None = None) -> list[tuple[str, Path]]:
    """Return candidate ``(browser_name, user_data_dir)`` pairs for the OS."""
    pk = _platform_key(platform)
    if pk == "win":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    elif pk == "mac":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return [(name, base.joinpath(*parts)) for name, parts in _USER_DATA_DIRS[pk]]


def _probe_cdp_http_endpoint(
    http_url: str, *, port: int, browser_name: str = "chromium", user_data_dir: str = "",
    source: str = "port_probe", timeout: float = 0.5, raise_on_blocked_ws: bool = False,
) -> DiscoveredCDPEndpoint | None:
    normalized_http, resolved_port, _ = _validate_loopback_http_endpoint(http_url)
    try:
        version = _http_get_json(f"{normalized_http}/json/version", timeout=timeout)
    except _NET_ERRORS:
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
        logger.warning("Rejecting CDP endpoint %s with non-loopback WS URL: %s", normalized_http, redact_cdp_tokens(ws_raw))
        return None
    return DiscoveredCDPEndpoint(
        browser_name=_infer_browser_name(version, fallback=browser_name),
        port=resolved_port or port, http_url=normalized_http, browser_ws_url=ws_url,
        user_data_dir=user_data_dir, source=source,
        browser_version=str(version.get("Browser") or ""),
        protocol_version=str(version.get("Protocol-Version") or ""),
    )


def _parse_devtools_active_port(active_port_file: Path) -> tuple[int, str] | None:
    try:
        lines = [line.strip() for line in active_port_file.read_text(encoding="utf-8").splitlines()]
    except OSError:
        return None
    if not lines or not lines[0].isdigit():
        return None
    port = int(lines[0])
    return (port, lines[1] if len(lines) >= 2 else "") if 1 <= port <= 65535 else None


def discover_local_cdp_endpoints(
    *, ports: Sequence[int] = DEFAULT_CDP_PORTS, custom_port: int | None = None,
    user_data_dirs: Sequence[tuple[str, Path]] | None = None, timeout: float = 0.5,
) -> list[DiscoveredCDPEndpoint]:
    """Discover live loopback CDP endpoints via port probing and ``DevToolsActivePort``."""
    endpoints_by_key: dict[tuple[int, str], DiscoveredCDPEndpoint] = {}
    candidate_ports: list[int] = []
    for raw_port in ([custom_port] if custom_port is not None else []) + list(ports):
        p = int(raw_port)
        if 1 <= p <= 65535 and p not in candidate_ports:
            candidate_ports.append(p)

    for port in candidate_ports:
        ep = _probe_cdp_http_endpoint(f"http://127.0.0.1:{port}", port=port, source="port_probe", timeout=timeout)
        if ep is not None:
            endpoints_by_key.setdefault((ep.port, ep.browser_ws_url), ep)

    dirs = list(user_data_dirs) if user_data_dirs is not None else get_candidate_user_data_dirs()
    for browser_name, dir_path in dirs:
        apf = Path(dir_path) / "DevToolsActivePort"
        parsed = _parse_devtools_active_port(apf) if apf.is_file() else None
        if parsed is None:
            continue
        ep = _probe_cdp_http_endpoint(
            f"http://127.0.0.1:{parsed[0]}", port=parsed[0], browser_name=browser_name,
            user_data_dir=str(dir_path), source="devtools_active_port", timeout=timeout,
        )
        if ep is None:
            continue
        key = (ep.port, ep.browser_ws_url)
        existing = endpoints_by_key.get(key)
        if existing is None:
            endpoints_by_key[key] = ep
        elif not existing.user_data_dir and ep.user_data_dir:
            endpoints_by_key[key] = replace(
                existing, browser_name=existing.browser_name or ep.browser_name,
                user_data_dir=ep.user_data_dir,
                browser_version=existing.browser_version or ep.browser_version,
                protocol_version=existing.protocol_version or ep.protocol_version,
            )

    result = list(endpoints_by_key.values())
    _emit_effect(
        "discover_local_cdp_endpoints", f"probing:{len(candidate_ports)}_ports",
        f"discovered:{len(result)}_endpoints", f"discover:{len(candidate_ports)}:{len(result)}",
        consumer_id="fractalpus.ghost_hands.real_browser_bridge.attach_user_browser",
        mechanism="cdp_endpoint_discovery", effective=bool(result), detail={"count": len(result)},
    )
    return result


def generate_user_cdp_launch_hint(
    *, port: int = 9222, browser: str = "chrome", platform: str | None = None,
    executable: str | None = None, user_data_dir: Path | str | None = None,
) -> str:
    """Return an OS-appropriate launch command with explicit isolated ``--user-data-dir``."""
    pk = _platform_key(platform)
    resolved = str(Path(user_data_dir) if user_data_dir is not None else default_swarm_profile_dir(platform=platform))
    profile_arg = f'--user-data-dir="{resolved}"' if any(ch.isspace() for ch in resolved) else f"--user-data-dir={resolved}"
    flags = f"--remote-debugging-port={int(port)} {profile_arg}"
    if executable:
        quoted = f'"{executable}"' if any(ch.isspace() for ch in executable) else executable
        return f"{quoted} {flags}"
    key = (browser or "chrome").strip().lower()
    norm = "edge" if key == "msedge" else key
    cmd = _LAUNCH_CMDS[pk].get(norm, _LAUNCH_CMDS[pk]["chrome"])
    return f'open -a "{cmd}" --args {flags}' if pk == "mac" else f"{cmd} {flags}"


class _BaseRealBrowser:
    """Shared state and CDP helpers for attached and persistent real browsers."""

    http_url: str = ""
    browser_ws_url: str = ""
    browser_name: str = ""
    pid: int | None = None
    _closed: bool = False

    def list_targets(self, *, timeout: float = 2.0, require_list: bool = True) -> list[dict[str, Any]]:
        normalized_http, _, _ = _validate_loopback_http_endpoint(self.http_url)
        try:
            data = _http_get_json(f"{normalized_http}/json/list", timeout=timeout)
        except _NET_ERRORS as exc:
            raise BridgeError(
                f"Failed to list targets from {normalized_http}/json/list: {exc}",
                details={"http_url": normalized_http},
            ) from exc
        if not isinstance(data, list):
            if require_list:
                raise BridgeError(
                    f"Unexpected /json/list response payload from {normalized_http}",
                    details={"http_url": normalized_http},
                )
            return []
        return [item for item in data if isinstance(item, dict)]

    def _build_info(
        self, *, mode: str, browser_name: str, profile_dir: str,
        tab_group_name: str = DEFAULT_SWARM_TAB_GROUP_NAME,
        tab_group_color: str = DEFAULT_SWARM_TAB_GROUP_COLOR,
        pid: int | None = None, user_tabs_preserved: int = 0, launch_hint: str = "",
    ) -> BridgeAttachResult:
        return BridgeAttachResult(
            mode=mode, http_url=self.http_url, browser_ws_url=self.browser_ws_url,
            browser_name=browser_name, profile_dir=profile_dir, tab_group_name=tab_group_name,
            tab_group_color=tab_group_color, pid=pid, user_tabs_preserved=user_tabs_preserved,
            launch_hint=launch_hint,
        )


class UserBrowserSession(_BaseRealBrowser):
    """Session attached to a user's running browser with strict user-tab safety."""

    def __init__(
        self, endpoint: DiscoveredCDPEndpoint, initial_user_target_ids: Iterable[str] = (),
        tab_group_name: str = DEFAULT_SWARM_TAB_GROUP_NAME,
        tab_group_color: str = DEFAULT_SWARM_TAB_GROUP_COLOR,
        allowlist: TargetAllowlist | None = None, allowed_origins: Iterable[str] = (),
        allow_public_https: bool = True, allow_sensitive_cdp: bool = False,
        allow_user_tabs: bool = False, transport: CDPTransport | None = None,
        event_handler: Any = None, timeout: float = 10.0,
        cdp_pool: PersistentCDPPool | None = None, auto_pool: bool = True,
    ) -> None:
        self.endpoint = endpoint
        self.http_url = _validate_loopback_http_endpoint(endpoint.http_url)[0] if endpoint.http_url else ""
        self.browser_ws_url = _validate_loopback_ws_url(endpoint.browser_ws_url) if endpoint.browser_ws_url else ""
        self.browser_name = endpoint.browser_name
        self.tab_group_name = tab_group_name
        self.tab_group_color = tab_group_color
        self.initial_user_target_ids: frozenset[str] = frozenset(
            tid_clean for tid in initial_user_target_ids if (tid_clean := str(tid).strip())
        )
        self.swarm_target_ids: set[str] = set()
        self.swarm_tabs: dict[str, SwarmTabHandle] = {}
        self.pid: int | None = None
        self._allowlist = allowlist if allowlist is not None else TargetAllowlist(
            allowed_origins=allowed_origins, allow_public_https=allow_public_https
        )
        self._allow_sensitive_cdp = bool(allow_sensitive_cdp)
        self._allow_user_tabs = bool(allow_user_tabs)
        self._transport: CDPTransport | None = transport
        self._event_handler = event_handler
        self._cdp_pool = cdp_pool
        self._auto_pool = bool(auto_pool)
        self._owns_transport = False
        self._transport_pooled = False
        self._channel: CDPChannelManager | None = None
        self._timeout = timeout
        self._swarm_window_id: int | None = None
        self._closed = False

    @property
    def channel(self) -> CDPChannelManager | None:
        return self._channel

    def list_targets(self) -> list[dict[str, Any]]:
        if not self.http_url:
            raise BridgeError("UserBrowserSession has no HTTP debug URL to list targets")
        return super().list_targets(timeout=self._timeout, require_list=True)

    async def _ensure_channel(self, *, timeout: float) -> CDPChannelManager:
        if self._channel is not None:
            return self._channel
        if self._transport is None:
            if not self.browser_ws_url:
                raise BridgeError("UserBrowserSession has no WebSocket URL to open a CDP channel")
            validated_ws = _validate_loopback_ws_url(self.browser_ws_url)
            if self._auto_pool:
                pool = self._cdp_pool if self._cdp_pool is not None else get_persistent_cdp_pool()
                ws_transport, _reused = await pool.aacquire(
                    validated_ws,
                    connect_timeout=timeout,
                    command_timeout=timeout,
                    event_handler=self._event_handler,
                )
                self._transport = ws_transport
                self._transport_pooled = True
                self._owns_transport = False
            else:
                ws_transport = WebSocketCDPTransport(
                    validated_ws,
                    connect_timeout=timeout,
                    command_timeout=timeout,
                    event_handler=self._event_handler,
                )
                await ws_transport.connect()
                self._transport = ws_transport
                self._transport_pooled = False
                self._owns_transport = True
        self._channel = CDPChannelManager(
            self._transport, allowlist=self._allowlist,
            protected_target_ids=self.initial_user_target_ids,
            allow_sensitive_cdp=self._allow_sensitive_cdp, allow_user_tabs=self._allow_user_tabs,
        )
        return self._channel

    async def evict_pooled_transport(self) -> bool:
        """Evict and close this session's pooled loopback CDP transport, if pooled."""
        if not self._transport_pooled or not self.browser_ws_url:
            return False
        pool = self._cdp_pool if self._cdp_pool is not None else get_persistent_cdp_pool()
        self._transport_pooled = False
        self._transport = None
        self._channel = None
        return await pool.aevict(self.browser_ws_url)

    async def _isolate_swarm_window(
        self, channel: CDPChannelManager, target_id: str, *, background: bool, timeout: float
    ) -> int | None:
        window_id: int | None = None
        cmd_timeout = min(timeout, 5.0)
        try:
            win_resp = await channel._send_browser_command(
                "Browser.getWindowForTarget", {"targetId": target_id}, timeout=cmd_timeout
            )
            result = win_resp.get("result") if isinstance(win_resp, dict) else None
            raw_wid = result.get("windowId") if isinstance(result, dict) else None
            if isinstance(raw_wid, int) and not isinstance(raw_wid, bool):
                window_id = raw_wid
        except Exception as exc:
            logger.debug("Browser.getWindowForTarget unavailable for target %s: %s", target_id, exc)
            return None
        if background and window_id is not None:
            for bounds in (
                {"windowState": "minimized"},
                {"left": -32000, "top": -32000, "width": 1280, "height": 800, "windowState": "normal"},
            ):
                try:
                    await channel._send_browser_command(
                        "Browser.setWindowBounds", {"windowId": window_id, "bounds": bounds}, timeout=cmd_timeout
                    )
                    break
                except Exception as exc:
                    logger.debug("Setting swarm window %s bounds %s failed: %s", window_id, bounds, exc)
        return window_id

    async def open_swarm_tab(
        self, url: str = "about:blank", *, origin: str | None = None,
        background: bool = True, timeout: float = 15.0,
    ) -> SwarmTabHandle:
        """Open a swarm-owned tab isolated from the user's tabs and windows."""
        refusal_emitted = False
        try:
            channel = await self._ensure_channel(timeout=timeout)
            is_first_tab = self._swarm_window_id is None and not self.swarm_tabs
            tab_session: CDPTabSession = await channel.create_tab(
                url=url, origin=origin, background=background, new_window=is_first_tab, timeout=timeout
            )
            if tab_session.target_id in self.initial_user_target_ids:
                _emit_effect(
                    "open_swarm_tab", "tab_open:requested", "tab_open:refused_user_target",
                    f"open_tab:refused:{tab_session.target_id}", mechanism="swarm_tab_open",
                    effective=False, detail={"target_id": tab_session.target_id, "reason": "user_target_protected"},
                )
                refusal_emitted = True
                raise BridgeError(
                    f"Refusing to adopt pre-existing user target {tab_session.target_id!r} as a swarm tab",
                    details={"target_id": tab_session.target_id},
                )
            window_id = self._swarm_window_id
            if is_first_tab:
                window_id = await self._isolate_swarm_window(
                    channel, tab_session.target_id, background=background, timeout=timeout
                )
                if window_id is not None:
                    self._swarm_window_id = window_id
            resolved_origin = tab_session.origin or (
                _normalize_origin(origin) if origin else ("" if url.strip().lower() == "about:blank" else _normalize_origin(url))
            )
            handle = SwarmTabHandle(
                target_id=tab_session.target_id, session_id=tab_session.session_id,
                url=tab_session.url or url, origin=resolved_origin,
                tab_group_name=self.tab_group_name, tab_group_color=self.tab_group_color,
                window_id=window_id, managed_by_swarm=True,
            )
            self.swarm_target_ids.add(handle.target_id)
            self.swarm_tabs[handle.target_id] = handle
        except Exception as exc:
            if not refusal_emitted:
                _emit_effect(
                    "open_swarm_tab", "tab_open:requested", f"tab_open:error:{type(exc).__name__}",
                    f"open_tab:error:{type(exc).__name__}", mechanism="swarm_tab_open",
                    effective=False, crash_count=1, detail={"error_type": type(exc).__name__},
                )
            raise
        _emit_effect(
            "open_swarm_tab", "tab_open:requested", f"tab_open:{handle.target_id}",
            f"open_tab:{handle.target_id}", mechanism="swarm_tab_open",
            detail={"target_id": handle.target_id, "window_id": window_id},
        )
        return handle

    async def close_swarm_tabs(
        self, *, preserve_target_ids: Iterable[str] = (), timeout: float = 5.0
    ) -> list[str]:
        """Close strictly swarm-owned tabs while never touching initial user tabs."""
        try:
            preserved = {tid_clean for tid in preserve_target_ids if (tid_clean := str(tid).strip())}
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
                                "Target.closeTarget", {"targetId": target_id}, timeout=timeout
                            )
                    except Exception as exc:
                        failed_ids.append(target_id)
                        logger.debug("Close for swarm target %s failed: %s", target_id, redact_cdp_tokens(str(exc)))
                        continue
                self.swarm_tabs.pop(target_id, None)
                self.swarm_target_ids.discard(target_id)
                closed_ids.append(target_id)
            if not (self.swarm_target_ids - self.initial_user_target_ids):
                self._swarm_window_id = None
        except Exception as exc:
            _emit_effect(
                "close_swarm_tabs", f"tabs_open:{len(self.swarm_target_ids)}",
                f"tabs_close:error:{type(exc).__name__}", f"close_tabs:error:{type(exc).__name__}",
                mechanism="swarm_tab_close", effective=False, crash_count=1,
                detail={"error_type": type(exc).__name__},
            )
            raise
        _emit_effect(
            "close_swarm_tabs", f"tabs_targeted:{len(safe_target_ids)}",
            f"tabs_closed:{len(closed_ids)}", f"close_tabs:{len(closed_ids)}",
            mechanism="swarm_tab_close", effective=bool(closed_ids) and not failed_ids,
            detail={"closed_count": len(closed_ids), "failed_count": len(failed_ids), "preserved_count": len(preserved)},
        )
        return closed_ids

    async def close(self, *, timeout: float = 5.0) -> None:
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
        return self._build_info(
            mode="attach_user", browser_name=self.endpoint.browser_name,
            profile_dir=self.endpoint.user_data_dir, tab_group_name=self.tab_group_name,
            tab_group_color=self.tab_group_color, pid=None,
            user_tabs_preserved=len(self.initial_user_target_ids),
        )

    async def __aenter__(self) -> UserBrowserSession:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()


def attach_user_browser(
    *, port: int | None = None, cdp_url: str | None = None,
    tab_group_name: str = DEFAULT_SWARM_TAB_GROUP_NAME,
    tab_group_color: str = DEFAULT_SWARM_TAB_GROUP_COLOR,
    allowlist: TargetAllowlist | None = None, allowed_origins: Iterable[str] = (),
    allow_public_https: bool = True, allow_live_browser_attach: bool = False,
    timeout: float = 2.0,
) -> UserBrowserSession:
    """Attach to a live local user browser over loopback CDP (opt-in required)."""
    if not allow_live_browser_attach:
        _emit_effect(
            "attach_user_browser", "attach:requested", "attach:denied_opt_in_required",
            "attach:opt_in_required", effective=False,
            detail={"reason": "LIVE_BROWSER_ATTACH_OPT_IN_REQUIRED"},
        )
        raise PermissionDeniedError(
            "Live browser profile attach requires explicit allow_live_browser_attach=True / --allow-live-browser-attach opt-in",
            code="LIVE_BROWSER_ATTACH_OPT_IN_REQUIRED",
            details={"code": "LIVE_BROWSER_ATTACH_OPT_IN_REQUIRED"},
        )
    hint_port = port if port is not None else 9222
    if cdp_url is not None:
        try:
            normalized_http, parsed_port, _ = _validate_loopback_http_endpoint(cdp_url)
            hint_port = parsed_port
            endpoint = _probe_cdp_http_endpoint(
                normalized_http, port=parsed_port, source="explicit_url", timeout=timeout, raise_on_blocked_ws=True
            )
        except BlockedOriginError:
            _emit_effect(
                "attach_user_browser", "attach:explicit_cdp_url", "attach:blocked_origin",
                f"attach:blocked:{hint_port}", effective=False, crash_count=1,
                detail={"reason": "BlockedOriginError"},
            )
            raise
        if endpoint is None:
            hint = generate_user_cdp_launch_hint(port=hint_port)
            _emit_effect(
                "attach_user_browser", "attach:explicit_cdp_url", "attach:no_endpoint",
                f"attach:no_endpoint:{hint_port}", effective=False,
                detail={"port": hint_port, "reason": "no_endpoint"},
            )
            raise BridgeError(
                f"No live CDP endpoint reachable at {normalized_http}. Start your browser with:\n  {hint}",
                details={"cdp_url": normalized_http, "port": hint_port, "launch_hint": hint},
            )
    else:
        discovered = (
            discover_local_cdp_endpoints(ports=(port,), user_data_dirs=(), timeout=timeout)
            if port is not None else discover_local_cdp_endpoints(timeout=timeout)
        )
        if not discovered:
            hint = generate_user_cdp_launch_hint(port=hint_port)
            _emit_effect(
                "attach_user_browser", "attach:auto_discover", "attach:no_endpoint",
                f"attach:no_endpoint:{hint_port}", effective=False,
                detail={"port": hint_port, "reason": "no_endpoint"},
            )
            raise BridgeError(
                f"No live local CDP browser endpoint found. Start your browser with:\n  {hint}",
                details={"port": hint_port, "launch_hint": hint},
            )
        endpoint = discovered[0]

    try:
        raw_targets = _http_get_json(f"{endpoint.http_url}/json/list", timeout=timeout)
    except _NET_ERRORS as exc:
        _emit_effect(
            "attach_user_browser", "attach:snapshot_tabs", "attach:json_list_failed",
            f"attach:json_list_failed:{endpoint.port}", effective=False, crash_count=1,
            detail={"port": endpoint.port, "reason": "json_list_failed"},
        )
        raise BridgeError(
            f"Connected to {endpoint.http_url} but failed to snapshot user tabs from /json/list: {redact_cdp_tokens(str(exc))}",
            details={"http_url": endpoint.http_url},
        ) from exc
    if not isinstance(raw_targets, list):
        _emit_effect(
            "attach_user_browser", "attach:snapshot_tabs", "attach:invalid_json_list",
            f"attach:invalid_json_list:{endpoint.port}", effective=False,
            detail={"port": endpoint.port, "reason": "invalid_json_list"},
        )
        raise BridgeError(f"Unexpected /json/list response from {endpoint.http_url}", details={"http_url": endpoint.http_url})
    initial_user_target_ids = frozenset(
        tid_clean for item in raw_targets
        if isinstance(item, dict) and (tid_clean := str(item.get("id") or "").strip())
    )
    session = UserBrowserSession(
        endpoint=endpoint, initial_user_target_ids=initial_user_target_ids,
        tab_group_name=tab_group_name, tab_group_color=tab_group_color,
        allowlist=allowlist, allowed_origins=allowed_origins,
        allow_public_https=allow_public_https, timeout=max(timeout, 10.0),
    )
    _emit_effect(
        "attach_user_browser", "attach:requested",
        f"attached:{endpoint.browser_name}:{endpoint.port}",
        f"attach:{endpoint.port}:{len(initial_user_target_ids)}",
        detail={"browser_name": endpoint.browser_name, "port": endpoint.port, "user_tabs_preserved": len(initial_user_target_ids)},
    )
    return session


def default_swarm_profile_dir(platform: str | None = None) -> Path:
    """Return the persistent user-data directory path for Mode 2 swarm browsers."""
    override = os.environ.get("FRACTALPUS_BROWSER_PROFILE_DIR", "").strip()
    if override:
        return Path(override)
    base = (
        Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        if _platform_key(platform) == "win"
        else Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    )
    return base / "fractalpus" / "browser-profile"


class PersistentSwarmBrowser(_BaseRealBrowser):
    """Real headed Chromium-family browser backed by a persistent profile directory."""

    def __init__(
        self, profile_dir: Path | str | None = None, executable: str | None = None, *,
        visible: bool = False, offscreen: bool = True,
        window_position: tuple[int, int] | None = None,
        window_size: tuple[int, int] = (1280, 800),
        disk_cache_size_bytes: int = DEFAULT_DISK_CACHE_SIZE_BYTES,
        startup_timeout: float = 15.0, extra_args: Sequence[str] = (),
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
        self.debug_url = self.http_url = self.browser_ws_url = ""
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
            self._executable, f"--user-data-dir={self.profile_dir}",
            f"--disk-cache-size={self._disk_cache_size_bytes}", "--remote-debugging-port=0",
            "--no-first-run", "--no-default-browser-check",
            *CHROMIUM_ANTI_THROTTLING_FLAGS, f"--window-size={width},{height}",
        ]
        pos = self._window_position if self._window_position is not None else (
            (-32000, -32000) if (not self.visible and self.offscreen) else None
        )
        if pos is not None:
            args.append(f"--window-position={int(pos[0])},{int(pos[1])}")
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
        apf = self.profile_dir / "DevToolsActivePort"
        if apf.is_file() and (parsed := _parse_devtools_active_port(apf)) is not None:
            return parsed[0]
        with self._stderr_lock:
            for line in self._stderr_lines:
                if match := _DEVTOOLS_WS_RE.search(line):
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
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = _CREATE_NO_WINDOW
        if sys.platform == "win32" and not self.visible and self.offscreen and hasattr(subprocess, "STARTUPINFO"):
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = 4  # SW_SHOWNOACTIVATE
            popen_kwargs["startupinfo"] = startupinfo
        self._proc = subprocess.Popen(
            args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", **popen_kwargs,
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
            self._stderr_thread = threading.Thread(target=self._read_stderr, args=(self._proc.stderr,), daemon=True)
            self._stderr_thread.start()

        deadline = time.monotonic() + self._startup_timeout
        last_error = ""
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                with self._stderr_lock:
                    tail = "".join(self._stderr_lines[-20:])
                _emit_effect(
                    "persistent_browser_start", "browser_start:launching",
                    f"browser_start:exited_{self._proc.returncode}", f"start:exited:{self.pid}",
                    effective=False, detail={"returncode": self._proc.returncode, "reason": "early_exit"},
                )
                raise BridgeError(f"Persistent swarm browser exited early with code {self._proc.returncode}: {tail.strip()}")
            if (port := self._discover_port()) is not None:
                self.port = port
                self.debug_url = self.http_url = f"http://127.0.0.1:{port}"
                try:
                    version = _http_get_json(f"{self.http_url}/json/version", timeout=2.0)
                    ws_raw = version.get("webSocketDebuggerUrl") if isinstance(version, dict) else None
                    if isinstance(ws_raw, str) and ws_raw.strip():
                        self.browser_ws_url = _validate_loopback_ws_url(ws_raw)
                        self.browser_name = _infer_browser_name(version, fallback=self.browser_name)
                        _emit_effect(
                            "persistent_browser_start", "browser_start:launching",
                            f"browser_start:cdp_ready:{self.port}", f"start:{self.pid}:{self.port}",
                            detail={"port": self.port, "browser_name": self.browser_name},
                        )
                        return
                except BlockedOriginError:
                    _emit_effect(
                        "persistent_browser_start", "browser_start:ws_validate",
                        "browser_start:blocked_origin", f"start:blocked:{self.pid}",
                        effective=False, crash_count=1, detail={"reason": "BlockedOriginError"},
                    )
                    raise
                except _NET_ERRORS as exc:
                    last_error = str(exc)
            time.sleep(0.05)

        _emit_effect(
            "persistent_browser_start", "browser_start:waiting_cdp", "browser_start:timeout",
            f"start:timeout:{self.pid}", effective=False,
            detail={"timeout_s": self._startup_timeout, "reason": "startup_timeout"},
        )
        raise BridgeError(
            f"Persistent swarm browser did not expose CDP endpoint within {self._startup_timeout}s"
            + (f" ({last_error})" if last_error else "")
        )

    def list_targets(self) -> list[dict[str, Any]]:
        return super().list_targets(timeout=2.0, require_list=False)

    def new_target(self, url: str = "about:blank") -> dict[str, Any]:
        encoded = urllib.parse.quote(url, safe="")
        try:
            data = _http_get_json(f"{self.http_url}/json/new?{encoded}", method="PUT", timeout=5.0)
        except _NET_ERRORS as exc:
            _emit_effect(
                "persistent_browser_new_target", "new_target:requested",
                f"new_target:error:{type(exc).__name__}", f"new_target:error:{self.port}",
                effective=False, crash_count=1, detail={"error_type": type(exc).__name__},
            )
            raise BridgeError(
                f"Failed to create target via {self.http_url}/json/new: {exc}",
                details={"http_url": self.http_url, "url": url},
            ) from exc
        if not isinstance(data, dict):
            _emit_effect(
                "persistent_browser_new_target", "new_target:requested",
                "new_target:invalid_response", f"new_target:invalid:{self.port}",
                effective=False, detail={"reason": "invalid_response"},
            )
            raise BridgeError(f"Unexpected /json/new response: {data!r}")
        tid = str(data.get("id") or "")
        _emit_effect(
            "persistent_browser_new_target", "new_target:requested",
            f"new_target:created:{tid or 'unknown'}", f"new_target:{tid or self.port}",
            detail={"target_id": tid},
        )
        return data

    def info(self) -> BridgeAttachResult:
        return self._build_info(
            mode="persistent_profile", browser_name=self.browser_name,
            profile_dir=str(self.profile_dir), pid=self.pid,
        )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc, errors = self._proc, []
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
            _emit_effect(
                "persistent_browser_close", f"browser_close:pid_{self.pid}",
                f"browser_close:errors_{len(errors)}", f"close:error:{self.pid}",
                effective=False, detail={"error_count": len(errors)},
            )
            raise BridgeError("; ".join(errors))
        _emit_effect(
            "persistent_browser_close", f"browser_close:pid_{self.pid}",
            "browser_close:closed_clean", f"close:ok:{self.pid}", detail={"pid": self.pid},
        )

    def __enter__(self) -> PersistentSwarmBrowser:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def acquire_real_browser(
    *, mode: str = "persistent_profile", allow_live_browser_attach: bool = False,
    port: int | None = None, cdp_url: str | None = None,
    profile_dir: Path | str | None = None, visible: bool = False, offscreen: bool = True,
    allowlist: TargetAllowlist | None = None, allowed_origins: Iterable[str] = (),
    allow_public_https: bool = True, executable: str | None = None,
    disk_cache_size_bytes: int = DEFAULT_DISK_CACHE_SIZE_BYTES, timeout: float = 15.0,
) -> UserBrowserSession | PersistentSwarmBrowser:
    """Acquire a real browser in ``persistent_profile``, ``attach``, or ``auto`` mode."""
    normalized_mode = (mode or "").strip().lower()

    def _launch() -> PersistentSwarmBrowser:
        return PersistentSwarmBrowser(
            profile_dir=profile_dir, executable=executable, visible=visible, offscreen=offscreen,
            disk_cache_size_bytes=disk_cache_size_bytes, startup_timeout=timeout,
        )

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
                port=port, cdp_url=cdp_url, allowlist=allowlist, allowed_origins=allowed_origins,
                allow_public_https=allow_public_https, allow_live_browser_attach=True, timeout=timeout,
            )
        elif normalized_mode in ("persistent_profile", "persistent", "profile"):
            session = _launch()
        elif normalized_mode == "auto":
            if not allow_live_browser_attach:
                session = _launch()
            else:
                try:
                    session = attach_user_browser(
                        port=port, cdp_url=cdp_url, allowlist=allowlist, allowed_origins=allowed_origins,
                        allow_public_https=allow_public_https, allow_live_browser_attach=True,
                        timeout=min(timeout, 2.0) if timeout > 0 else 2.0,
                    )
                except BlockedOriginError:
                    raise
                except BridgeError as exc:
                    logger.debug("No attachable local user browser (%s); falling back to persistent profile", redact_cdp_tokens(str(exc)))
                    session = _launch()
        else:
            raise ValueError(
                f"Unsupported real browser mode {mode!r}; expected 'persistent_profile', 'persistent', 'profile', 'attach', 'attach_user', or 'auto'"
            )
    except (PermissionDeniedError, BlockedOriginError, BridgeError, ValueError) as exc:
        _emit_effect(
            "acquire_real_browser", f"acquire:mode_{normalized_mode or 'empty'}",
            f"acquire:error:{type(exc).__name__}",
            f"acquire:error:{normalized_mode or 'empty'}:{type(exc).__name__}",
            effective=False, crash_count=1,
            detail={"mode": normalized_mode, "error_type": type(exc).__name__},
        )
        raise
    _emit_effect(
        "acquire_real_browser", f"acquire:mode_{normalized_mode}",
        f"acquire:ready:{type(session).__name__}",
        f"acquire:ok:{normalized_mode}:{type(session).__name__}",
        detail={"mode": normalized_mode, "result_type": type(session).__name__},
    )
    return session


def ensure_dual_mode_cdp_bridge(
    *,
    host: str = "127.0.0.1",
    port: int = 9222,
    timeout: float = 0.5,
) -> dict[str, Any]:
    """Probe and report dual-mode loopback CDP bridge status with zero invented caps.

    Enforces loopback hosts only (``127.0.0.1``, ``::1``, ``localhost``) and
    probes any already-running CDP endpoint before returning structured status.
    """
    raw_host = (host or "").strip()
    clean_host = raw_host[1:-1] if raw_host.startswith("[") and raw_host.endswith("]") else raw_host
    profile_dir = str(default_swarm_profile_dir())
    valid_port = isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535
    safe_port = port if valid_port else 9222
    launch_hint = generate_user_cdp_launch_hint(port=safe_port, user_data_dir=profile_dir)
    pool_stats = get_persistent_cdp_pool().stats()

    if clean_host.lower() not in _LOOPBACK_HOSTS or not valid_port:
        return {
            "ok": False,
            "cdp_live": False,
            "mode": "auto_dual",
            "host": raw_host,
            "port": port,
            "http_url": "",
            "browser_ws_url": "",
            "browser_name": "",
            "browser_version": "",
            "user_data_dir": profile_dir,
            "persistent_profile_dir": profile_dir,
            "launch_hint": launch_hint,
            "attach_available": False,
            "persistent_available": bool(find_chromium_executable()),
            "pooled_connections": pool_stats["active_connections"],
            "auto_attach_pool": True,
            "max_tabs": None,
            "error": (
                f"CDP bridge is restricted to loopback hosts {sorted(_LOOPBACK_HOSTS)} "
                f"and ports 1..65535, got host={raw_host!r}, port={port!r}."
            ),
        }

    host_display = f"[{clean_host}]" if ":" in clean_host else clean_host
    http_url = f"http://{host_display}:{port}"
    endpoint = _probe_cdp_http_endpoint(
        http_url,
        port=port,
        source="ensure_dual_mode_cdp_bridge",
        timeout=timeout,
    )
    persistent_available = bool(find_chromium_executable())
    if endpoint is not None:
        return {
            "ok": True,
            "cdp_live": True,
            "mode": "auto_dual",
            "host": clean_host,
            "port": endpoint.port,
            "http_url": endpoint.http_url,
            "browser_ws_url": redact_cdp_tokens(endpoint.browser_ws_url),
            "browser_name": endpoint.browser_name,
            "browser_version": endpoint.browser_version,
            "user_data_dir": endpoint.user_data_dir or profile_dir,
            "persistent_profile_dir": profile_dir,
            "launch_hint": launch_hint,
            "attach_available": True,
            "persistent_available": persistent_available,
            "pooled_connections": pool_stats["active_connections"],
            "auto_attach_pool": True,
            "max_tabs": None,
            "error": None,
        }

    return {
        "ok": False,
        "cdp_live": False,
        "mode": "auto_dual",
        "host": clean_host,
        "port": port,
        "http_url": http_url,
        "browser_ws_url": "",
        "browser_name": "",
        "browser_version": "",
        "user_data_dir": profile_dir,
        "persistent_profile_dir": profile_dir,
        "launch_hint": launch_hint,
        "attach_available": False,
        "persistent_available": persistent_available,
        "pooled_connections": pool_stats["active_connections"],
        "auto_attach_pool": True,
        "max_tabs": None,
        "error": f"No live loopback CDP endpoint reachable at {http_url}.",
    }


__all__ = [
    "BridgeAttachResult",
    "CHROMIUM_ANTI_THROTTLING_FLAGS",
    "DEFAULT_CDP_PORTS",
    "DEFAULT_DISK_CACHE_SIZE_BYTES",
    "DEFAULT_SWARM_TAB_GROUP_COLOR",
    "DEFAULT_SWARM_TAB_GROUP_NAME",
    "DiscoveredCDPEndpoint",
    "PROFILE_LOCK_FILENAME",
    "PersistentCDPPool",
    "PersistentSwarmBrowser",
    "ProfileDirectoryLock",
    "SwarmTabHandle",
    "UserBrowserSession",
    "WindowsJobObject",
    "acquire_real_browser",
    "attach_user_browser",
    "default_swarm_profile_dir",
    "discover_local_cdp_endpoints",
    "ensure_dual_mode_cdp_bridge",
    "generate_user_cdp_launch_hint",
    "get_candidate_user_data_dirs",
    "get_persistent_cdp_pool",
    "redact_cdp_tokens",
    "redact_cdp_value",
]
