"""Multi-tab cursor-free Chrome DevTools Protocol (CDP) channel manager.

Enables simultaneous command dispatch across multiple ``sessionId`` / ``targetId``
tabs without stealing window or cursor focus. Enforces a fail-closed kill switch
and target/origin allowlist using the typed exceptions from ``fractalpus.ghost_hands.errors``.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import ctypes
import fnmatch
import importlib.util
import ipaddress
import itertools
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, urlparse

from fractalpus.ghost_hands.errors import (
    BlockedOriginError,
    BridgeError,
    KillSwitchError,
    PermissionDeniedError,
)

logger = logging.getLogger(__name__)


def _emit_ghost_hands_decision_effect(**kwargs: Any) -> dict[str, Any] | None:
    from fractalpus.ghost_hands.browser_executor import emit_ghost_hands_decision_effect

    crashed = kwargs.pop("crashed", False)
    kwargs.pop("provenance", None)
    return emit_ghost_hands_decision_effect("fractalpus.ghost_hands.cdp_channel", crash_count=1 if crashed else 0, **kwargs)


MAX_WS_FRAME_BYTES: int = 16 * 1024 * 1024  # 16 MiB
CHROMIUM_ANTI_THROTTLING_FLAGS: tuple[str, ...] = (
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
    "--disable-features=CalculateNativeWinOcclusion",
)
DEFAULT_DISK_CACHE_SIZE_BYTES: int = 268_435_456  # 256 MiB
DEFAULT_CDP_DENIED_METHOD_PATTERNS: tuple[str, ...] = (
    "Network.get*Cookies",
    "Storage.*",
    "IndexedDB.*",
    "Browser.getHistories",
)
PROFILE_LOCK_FILENAME: str = ".fractalpus_profile.lock"

_CDP_CAPABILITY_TOKEN_RE = re.compile(
    r"(/devtools/(?:browser|page|target)/)[^\s\"'<>/?#,;}\])]+",
    re.IGNORECASE,
)


def redact_cdp_tokens(text: str) -> str:
    """Mask CDP capability tokens in WebSocket URLs and log/error strings."""
    if not text:
        return text
    return _CDP_CAPABILITY_TOKEN_RE.sub(r"\1<redacted>", text)


def redact_cdp_value(value: Any) -> Any:
    """Recursively mask CDP capability tokens in strings, dicts, lists, and tuples."""
    if isinstance(value, str):
        return redact_cdp_tokens(value)
    if isinstance(value, dict):
        return {redact_cdp_value(k): redact_cdp_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_cdp_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_cdp_value(item) for item in value)
    return value


def is_cdp_method_denied(
    method: str,
    *,
    extra_denied: Iterable[str] = (),
    allowed_methods: Iterable[str] = (),
) -> bool:
    """Return True if *method* matches a denied CDP method pattern and is not allowed."""
    clean_method = (method or "").strip()
    if not clean_method:
        return False
    for pat in allowed_methods:
        clean_pat = (pat or "").strip()
        if clean_pat and (clean_method == clean_pat or fnmatch.fnmatchcase(clean_method, clean_pat)):
            return False
    for pat in (*DEFAULT_CDP_DENIED_METHOD_PATTERNS, *extra_denied):
        clean_pat = (pat or "").strip()
        if clean_pat and (clean_method == clean_pat or fnmatch.fnmatchcase(clean_method, clean_pat)):
            return True
    return False


_CREATE_NO_WINDOW: int = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_PROCESS_SET_QUOTA_AND_TERMINATE = 0x0300


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint64) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
    )]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION), ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


_KERNEL32_SIGS: tuple[tuple[str, list[Any], Any], ...] = (
    ("CreateJobObjectW", [ctypes.c_void_p, ctypes.c_wchar_p], ctypes.c_void_p),
    ("SetInformationJobObject", [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32], ctypes.c_int),
    ("AssignProcessToJobObject", [ctypes.c_void_p, ctypes.c_void_p], ctypes.c_int),
    ("TerminateJobObject", [ctypes.c_void_p, ctypes.c_uint32], ctypes.c_int),
    ("OpenProcess", [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32], ctypes.c_void_p),
    ("CloseHandle", [ctypes.c_void_p], ctypes.c_int),
)


class WindowsJobObject:
    """Windows kernel Job Object configured with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``.

    Ensures owned Chromium child processes are terminated when the parent exits.
    No-op on non-Windows platforms and fail-safe on nested-job / access-denied errors.
    """

    def __init__(self) -> None:
        self._handle: int | None = None
        self._kernel32: Any = None
        self.active: bool = False
        if sys.platform != "win32":
            return
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            for name, argtypes, restype in _KERNEL32_SIGS:
                fn = getattr(k32, name)
                fn.argtypes, fn.restype = argtypes, restype
            handle = k32.CreateJobObjectW(None, None)
            if not handle:
                return
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = k32.SetInformationJobObject(
                ctypes.c_void_p(handle), _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info), ctypes.sizeof(info),
            )
            if not ok:
                k32.CloseHandle(ctypes.c_void_p(handle))
                return
            self._kernel32, self._handle, self.active = k32, int(handle), True
        except Exception as exc:
            logger.debug("WindowsJobObject initialization failed safely: %s", redact_cdp_tokens(str(exc)))
            self._handle, self.active = None, False

    def assign_process(self, proc_or_pid: subprocess.Popen[Any] | int) -> bool:
        """Assign a ``Popen`` process or integer PID to this job object."""
        if not self.active or self._handle is None or self._kernel32 is None:
            return False
        k32, owned_handle = self._kernel32, None
        try:
            raw_h = None if isinstance(proc_or_pid, int) else getattr(proc_or_pid, "_handle", None)
            if raw_h is not None:
                proc_handle = int(raw_h)
            else:
                pid = proc_or_pid if isinstance(proc_or_pid, int) else getattr(proc_or_pid, "pid", None)
                if not isinstance(pid, int):
                    return False
                opened = k32.OpenProcess(_PROCESS_SET_QUOTA_AND_TERMINATE, 0, pid)
                if not opened:
                    return False
                owned_handle = proc_handle = int(opened)
            return bool(k32.AssignProcessToJobObject(ctypes.c_void_p(self._handle), ctypes.c_void_p(proc_handle)))
        except Exception as exc:
            logger.debug("WindowsJobObject.assign_process failed safely: %s", redact_cdp_tokens(str(exc)))
            return False
        finally:
            if owned_handle is not None:
                try:
                    k32.CloseHandle(ctypes.c_void_p(owned_handle))
                except Exception:
                    pass

    def terminate(self, exit_code: int = 1) -> bool:
        """Terminate all processes assigned to this job object."""
        if not self.active or self._handle is None or self._kernel32 is None:
            return False
        try:
            return bool(self._kernel32.TerminateJobObject(ctypes.c_void_p(self._handle), int(exit_code)))
        except Exception as exc:
            logger.debug("WindowsJobObject.terminate failed safely: %s", redact_cdp_tokens(str(exc)))
            return False

    def close(self) -> None:
        """Close the job object handle."""
        handle, k32 = self._handle, self._kernel32
        self._handle, self.active = None, False
        if handle is not None and k32 is not None:
            try:
                k32.CloseHandle(ctypes.c_void_p(handle))
            except Exception as exc:
                logger.debug("WindowsJobObject.close failed safely: %s", redact_cdp_tokens(str(exc)))


class ProfileDirectoryLock:
    """Exclusive non-blocking cross-platform lock for a Chromium profile directory."""

    def __init__(self, profile_dir: Path | str) -> None:
        self.profile_dir = Path(profile_dir)
        self.lock_path = self.profile_dir / PROFILE_LOCK_FILENAME
        self._fd: int | None = None
        self._locked: bool = False

    @property
    def is_locked(self) -> bool:
        return self._locked

    def _lock_details(self, code: str) -> dict[str, str]:
        return {"code": code, "profile_dir": str(self.profile_dir), "lock_path": str(self.lock_path)}

    def acquire(self) -> None:
        """Acquire an exclusive non-blocking lock on ``.fractalpus_profile.lock``."""
        if self._locked:
            return
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if sys.platform == "win32":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            try:
                os.close(fd)
            except OSError:
                pass
            raise BridgeError(
                redact_cdp_tokens(f"Profile directory is already locked: {self.profile_dir}"),
                code="PROFILE_LOCKED",
                details=self._lock_details("PROFILE_LOCKED"),
            ) from exc
        self._fd, self._locked = fd, True

    def unlink_stale_devtools_active_port(self) -> bool:
        """Unlink ``<profile_dir>/DevToolsActivePort`` if holding the profile lock."""
        if not self._locked:
            raise BridgeError(
                "Cannot unlink DevToolsActivePort without holding the profile lock",
                code="PROFILE_LOCK_NOT_HELD",
                details=self._lock_details("PROFILE_LOCK_NOT_HELD"),
            )
        active_port = self.profile_dir / "DevToolsActivePort"
        if active_port.is_file():
            try:
                active_port.unlink()
                return True
            except OSError as exc:
                logger.debug("Failed to unlink stale DevToolsActivePort %s: %s", active_port, redact_cdp_tokens(str(exc)))
        return False

    def release(self) -> None:
        """Release the exclusive lock and close the underlying file descriptor."""
        fd, was_locked = self._fd, self._locked
        self._fd, self._locked = None, False
        if fd is None:
            return
        try:
            if was_locked:
                if sys.platform == "win32":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError as exc:
            logger.debug("ProfileDirectoryLock unlock failed: %s", redact_cdp_tokens(str(exc)))
        finally:
            try:
                os.close(fd)
            except OSError as exc:
                logger.debug("ProfileDirectoryLock close failed: %s", redact_cdp_tokens(str(exc)))

    def __enter__(self) -> ProfileDirectoryLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_BLOCKED_METADATA_HOSTS: frozenset[str] = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata.azure.internal",
        "metadata.aws.internal",
    }
)
_METADATA_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.100.100.200/32"),
    ipaddress.ip_network("fd00:ec2::254/128"),
)
_LOOPBACK_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
)
_NON_PUBLIC_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.IPv4Network((int.from_bytes(bytes((10, 0, 0, 0)), "big"), 8)),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.IPv4Network((int.from_bytes(bytes((172, 16, 0, 0)), "big"), 12)),
    ipaddress.IPv4Network((int.from_bytes(bytes((192, 168, 0, 0)), "big"), 16)),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
)
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_NUMERIC_LABEL_RE = re.compile(r"^(?:0x[0-9a-f]+|0o[0-7]+|0b[01]+|\d+)$")
_ALPHA_TLD_RE = re.compile(r"^[a-z]{2,63}$")
_DEFAULT_PID_REGISTRY_PATH = Path(".ops/browser_farm_pids.json")
_PID_REGISTRY_LOCK = threading.Lock()
_OWN_REGISTERED_PIDS: set[int] = set()


def _get_pid_registry_path() -> Path:
    override = os.environ.get("FRACTALPUS_BROWSER_PID_REGISTRY", "").strip()
    if override:
        return Path(override)
    return _DEFAULT_PID_REGISTRY_PATH


def _load_pid_registry_unlocked(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logger.warning("Failed to read browser PID registry %s: %s", path, exc)
        return {}


def _write_pid_registry_unlocked(path: Path, data: dict[str, Any]) -> None:
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".browser_farm_pids_",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            json.dump(data, tmp, indent=2, sort_keys=True)
            tmp.flush()
        os.replace(tmp_path, path)
        tmp_path = None
    except OSError as exc:
        logger.warning("Failed to write browser PID registry %s: %s", path, exc)
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                logger.debug("Failed to remove temp PID registry file %s: %s", tmp_path, cleanup_exc)


def _register_browser_pid(pid: int, *, executable: str = "") -> None:
    path = _get_pid_registry_path()
    with _PID_REGISTRY_LOCK:
        _OWN_REGISTERED_PIDS.add(pid)
        data = _load_pid_registry_unlocked(path)
        data[str(pid)] = {
            "pid": pid,
            "owner_pid": os.getpid(),
            "executable": executable,
            "started_at": time.time(),
        }
        _write_pid_registry_unlocked(path, data)


def _unregister_browser_pid(pid: int) -> None:
    path = _get_pid_registry_path()
    with _PID_REGISTRY_LOCK:
        _OWN_REGISTERED_PIDS.discard(pid)
        if not path.is_file():
            return
        data = _load_pid_registry_unlocked(path)
        if str(pid) in data:
            data.pop(str(pid), None)
            _write_pid_registry_unlocked(path, data)


def _cleanup_own_browser_pids() -> None:
    with _PID_REGISTRY_LOCK:
        pids = list(_OWN_REGISTERED_PIDS)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError as exc:
            logger.debug("atexit cleanup skipped PID %s: %s", pid, exc)
        _unregister_browser_pid(pid)


atexit.register(_cleanup_own_browser_pids)


def _validate_loopback_http_url(url: str) -> tuple[str, int, str]:
    """Validate that *url* targets a loopback HTTP/HTTPS host.

    Returns ``(host, port, path_with_query)``. Raises :class:`BlockedOriginError`
    for any non-loopback host or unsupported scheme.
    """
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise BlockedOriginError(
            f"Unsupported URL scheme for CDP loopback capture: {parsed.scheme!r}"
        )
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise BlockedOriginError(
            f"CDP loopback capture is restricted to loopback hosts {sorted(_LOOPBACK_HOSTS)}, got {host!r}"
        )
    default_port = 443 if parsed.scheme == "https" else 80
    port = int(parsed.port or default_port)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return host, port, path


class CDPTransport(Protocol):
    """Minimal async transport contract for sending CDP JSON payloads."""

    async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Transmit a CDP command payload and return the decoded response."""
        ...


@dataclass(frozen=True)
class CDPTabSession:
    """Registered CDP tab binding ``targetId`` to a flattened ``sessionId``."""

    target_id: str
    session_id: str
    origin: str
    title: str = ""
    url: str = ""


@dataclass(frozen=True)
class CDPCommand:
    """Single command targeted at a specific tab ``session_id``."""

    session_id: str
    method: str
    params: dict[str, Any] = field(default_factory=dict)
    timeout: float | None = None


def _normalize_origin(value: str) -> str:
    """Normalize an origin or URL string to ``scheme://netloc`` (lowercase)."""
    raw = (value or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    return raw.lower().rstrip("/")


def _is_loopback_hostname(host: str) -> bool:
    return host == "localhost" or host.endswith(".localhost") or host.endswith(".local")


def _try_parse_ip(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    cleaned = raw.strip().strip("[]").split("%", 1)[0]
    if not cleaned:
        return None
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        return None


def _is_valid_public_fqdn(host: str) -> bool:
    if not host or "." not in host or len(host) > 253:
        return False
    labels = host.split(".")
    if len(labels) < 2:
        return False
    for label in labels:
        if not label or not _DNS_LABEL_RE.match(label):
            return False
    if not _ALPHA_TLD_RE.match(labels[-1]):
        return False
    if all(_NUMERIC_LABEL_RE.match(label) for label in labels):
        return False
    return True


def _ip_in_networks(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
) -> bool:
    return any(ip.version == net.version and ip in net for net in networks)


def _assert_ip_allowed(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_loopback: bool, url: str
) -> None:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _assert_ip_allowed(ip.ipv4_mapped, allow_loopback=allow_loopback, url=url)
        if ip.sixtofour is not None:
            _assert_ip_allowed(ip.sixtofour, allow_loopback=allow_loopback, url=url)
            raise BlockedOriginError(f"6to4 IPv6 address blocked: {ip}", details={"url": url, "ip": str(ip)})
        if ip.teredo is not None:
            for part in ip.teredo:
                _assert_ip_allowed(part, allow_loopback=allow_loopback, url=url)
            raise BlockedOriginError(f"Teredo IPv6 address blocked: {ip}", details={"url": url, "ip": str(ip)})
    if _ip_in_networks(ip, _METADATA_NETWORKS):
        raise BlockedOriginError(f"Cloud metadata IP address blocked: {ip}", details={"url": url, "ip": str(ip)})
    if ip.is_loopback or _ip_in_networks(ip, _LOOPBACK_NETWORKS):
        if allow_loopback:
            return
        raise BlockedOriginError(f"Loopback IP address blocked: {ip}", details={"url": url, "ip": str(ip)})
    if _ip_in_networks(ip, _NON_PUBLIC_NETWORKS):
        raise BlockedOriginError(f"Non-public IP address blocked: {ip}", details={"url": url, "ip": str(ip)})
    if ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved or not ip.is_global:
        raise BlockedOriginError(f"Non-global IP address blocked: {ip}", details={"url": url, "ip": str(ip)})


def _format_validated_origin(scheme: str, netloc: str, host: str, port: int | None) -> str:
    if "@" in netloc:
        host_part = f"[{host}]" if ":" in host else host
        return f"{scheme}://{host_part}:{port}" if port is not None else f"{scheme}://{host_part}"
    return f"{scheme}://{netloc.lower()}"


def _validate_ip_list(
    host: str, ip_list: Sequence[Any], *, allow_loopback: bool, url: str
) -> None:
    for ip_str in ip_list:
        ip_obj = _try_parse_ip(str(ip_str))
        if ip_obj is None:
            raise BlockedOriginError(
                f"DNS returned unparseable address {ip_str!r} for {host!r}",
                details={"url": url, "host": host, "resolved_ip": ip_str},
            )
        _assert_ip_allowed(ip_obj, allow_loopback=allow_loopback, url=url)


def _validate_resolved_ips(
    host: str, dns_resolver: Callable[[str], Sequence[str]], *, allow_loopback: bool, url: str
) -> None:
    try:
        resolved = dns_resolver(host)
    except BlockedOriginError:
        raise
    except Exception as exc:
        raise BlockedOriginError(f"DNS resolution failed for {host!r}: {exc}", details={"url": url, "host": host}) from exc
    ip_list = list(resolved) if resolved is not None else []
    if not ip_list:
        raise BlockedOriginError(f"DNS resolution returned no addresses for {host!r}", details={"url": url, "host": host})
    _validate_ip_list(host, ip_list, allow_loopback=allow_loopback, url=url)


def validate_public_web_origin(
    url: str,
    *,
    allow_http: bool = False,
    allow_loopback: bool = False,
    dns_resolver: Callable[[str], Sequence[str]] | None = None,
    strict_dns: bool = False,
) -> str:
    """Validate *url* as an SSRF-safe public web origin.

    Returns normalized ``scheme://netloc`` (lowercase) on success.
    Raises :class:`BlockedOriginError` on any disallowed scheme, metadata host,
    private/non-global IP, loopback host (unless *allow_loopback* is True),
    invalid hostname, or DNS failure when *dns_resolver* is provided or
    *strict_dns* is True.
    """
    raw = (url or "").strip()
    if not raw:
        raise BlockedOriginError("Empty URL or origin is not allowed")
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in (("https", "http") if allow_http else ("https",)):
        raise BlockedOriginError(f"Unsupported or disallowed URL scheme: {scheme!r}", details={"url": raw, "scheme": scheme})
    if not parsed.netloc:
        raise BlockedOriginError(f"URL missing host/netloc: {raw!r}", details={"url": raw})
    try:
        port = parsed.port
    except ValueError as exc:
        raise BlockedOriginError(f"URL has invalid port: {raw!r}", details={"url": raw}) from exc
    raw_host = (parsed.hostname or "").strip().lower()
    if not raw_host:
        raise BlockedOriginError(f"URL missing hostname: {raw!r}", details={"url": raw})
    host_no_zone = raw_host.split("%", 1)[0]
    host_check = host_no_zone.rstrip(".")
    if not host_check:
        raise BlockedOriginError(f"URL has invalid empty hostname: {raw!r}", details={"url": raw})
    if host_check in _BLOCKED_METADATA_HOSTS:
        raise BlockedOriginError(f"Cloud metadata hostname blocked: {host_check!r}", details={"url": raw, "host": host_check})
    if _is_loopback_hostname(host_check):
        if not allow_loopback:
            raise BlockedOriginError(f"Loopback hostname blocked: {host_check!r}", details={"url": raw, "host": host_check})
        if dns_resolver is not None:
            _validate_resolved_ips(host_check, dns_resolver, allow_loopback=allow_loopback, url=raw)
        return _format_validated_origin(scheme, parsed.netloc, host_check, port)
    literal_ip = _try_parse_ip(host_no_zone)
    if literal_ip is not None:
        _assert_ip_allowed(literal_ip, allow_loopback=allow_loopback, url=raw)
        return _format_validated_origin(scheme, parsed.netloc, host_check, port)
    if "%" in raw_host or ":" in host_no_zone:
        raise BlockedOriginError(f"Invalid IP or hostname format: {raw_host!r}", details={"url": raw, "host": raw_host})
    if not _is_valid_public_fqdn(host_check):
        raise BlockedOriginError(f"Invalid or non-public hostname: {host_check!r}", details={"url": raw, "host": host_check})
    if dns_resolver is not None:
        _validate_resolved_ips(host_check, dns_resolver, allow_loopback=allow_loopback, url=raw)
        return _format_validated_origin(scheme, parsed.netloc, host_check, port)
    try:
        addr_infos = socket.getaddrinfo(host_check, None)
    except (socket.gaierror, OSError) as exc:
        if strict_dns:
            raise BlockedOriginError(f"DNS resolution failed in strict mode for {host_check!r}: {exc}", details={"url": raw, "host": host_check}) from exc
        return _format_validated_origin(scheme, parsed.netloc, host_check, port)
    resolved_ips = [info[4][0] for info in addr_infos if info[4] and isinstance(info[4][0], str)]
    if not resolved_ips:
        if strict_dns:
            raise BlockedOriginError(f"DNS resolution returned no addresses for {host_check!r}", details={"url": raw, "host": host_check})
        return _format_validated_origin(scheme, parsed.netloc, host_check, port)
    _validate_ip_list(host_check, resolved_ips, allow_loopback=allow_loopback, url=raw)
    return _format_validated_origin(scheme, parsed.netloc, host_check, port)


class TargetAllowlist:
    """Fail-closed allowlist for CDP origins and target IDs.

    By default, an empty allowlist allows validated public HTTPS origins while
    still blocking private, loopback, link-local, and metadata IPs. Explicit
    ``allow_all_origins``, ``allow_public_http``, or ``allow_loopback`` must be
    passed to relax further; set ``allow_public_https=False`` for strict
    explicit-origin filtering.
    """

    def __init__(
        self,
        allowed_origins: Iterable[str] = (),
        allowed_target_ids: Iterable[str] | None = None,
        *,
        allow_all_origins: bool = False,
        allow_public_https: bool = True,
        allow_public_http: bool = False,
        allow_loopback: bool = False,
        dns_resolver: Callable[[str], Sequence[str]] | None = None,
        strict_dns: bool = False,
    ) -> None:
        self.allowed_origins: frozenset[str] = frozenset(
            norm for item in allowed_origins if (norm := _normalize_origin(item))
        )
        self.allowed_target_ids: frozenset[str] | None = (
            frozenset(tid.strip() for tid in allowed_target_ids if tid.strip())
            if allowed_target_ids is not None
            else None
        )
        self.allow_all_origins = allow_all_origins
        self.allow_public_https = allow_public_https
        self.allow_public_http = allow_public_http
        self.allow_loopback = allow_loopback
        self.dns_resolver = dns_resolver
        self.strict_dns = strict_dns

    def _check_target_id(self, target_id: str) -> str:
        clean_tid = (target_id or "").strip()
        if not clean_tid:
            raise PermissionDeniedError(
                "CDP target_id must be non-empty",
                details={"target_id": target_id},
            )
        if self.allowed_target_ids is not None and clean_tid not in self.allowed_target_ids:
            raise PermissionDeniedError(
                f"CDP target_id not allowlisted: {clean_tid}",
                details={"target_id": clean_tid},
            )
        return clean_tid

    def _check_origin(self, origin: str, *, target_id: str = "") -> None:
        norm_origin = _normalize_origin(origin)
        if self.allow_all_origins:
            return
        if norm_origin and norm_origin in self.allowed_origins:
            return
        if self.allow_public_https or self.allow_public_http:
            validate_public_web_origin(
                origin,
                allow_http=self.allow_public_http,
                allow_loopback=self.allow_loopback,
                dns_resolver=self.dns_resolver,
                strict_dns=self.strict_dns,
            )
            return
        details: dict[str, Any] = {"origin": origin}
        if target_id:
            details["target_id"] = target_id
        raise BlockedOriginError(
            f"CDP origin blocked by allowlist: {origin!r}",
            details=details,
        )

    def check_target(self, target_id: str, origin: str) -> None:
        """Validate *target_id* and *origin*; raise Ghost Hands terminal errors on denial."""
        clean_tid = self._check_target_id(target_id)
        self._check_origin(origin, target_id=clean_tid)


class CDPChannelManager:
    """Lightweight concurrent multi-tab CDP channel manager.

    Routes commands strictly by ``sessionId`` (flattened CDP session mode) so
    multiple tabs can be driven in parallel without focus steal.
    """

    def __init__(
        self,
        transport: CDPTransport,
        allowlist: TargetAllowlist | None = None,
        *,
        kill_switch: Callable[[], bool] | None = None,
        allow_sensitive_cdp: bool = False,
        allowed_denied_methods: Iterable[str] = (),
        protected_target_ids: Iterable[str] = (),
        allow_user_tabs: bool = False,
    ) -> None:
        self._transport = transport
        self._allowlist = allowlist if allowlist is not None else TargetAllowlist()
        self._external_kill_switch = kill_switch
        self._allow_sensitive_cdp = allow_sensitive_cdp
        self._allowed_denied_methods: frozenset[str] = frozenset(
            m.strip() for m in allowed_denied_methods if m and m.strip()
        )
        self._protected_target_ids: frozenset[str] = frozenset(
            tid.strip() for tid in protected_target_ids if tid and tid.strip()
        )
        self._allow_user_tabs = allow_user_tabs
        self._killed = False
        self._kill_reason = ""
        self._id_counter = itertools.count(1)
        self._sessions: dict[str, CDPTabSession] = {}
        self._target_to_session: dict[str, str] = {}
        self._inert_blank_sessions: set[str] = set()
        self._close_tasks: set[asyncio.Task[None]] = set()

    def _assert_method_allowed(self, method: str) -> None:
        if self._allow_sensitive_cdp:
            return
        if is_cdp_method_denied(method, allowed_methods=self._allowed_denied_methods):
            raise PermissionDeniedError(
                redact_cdp_tokens(f"CDP method denied by policy: {method!r}"),
                code="CDP_METHOD_DENIED",
                details={"method": method, "code": "CDP_METHOD_DENIED"},
            )

    def _assert_target_not_protected(self, target_id: str) -> None:
        if self._allow_user_tabs:
            return
        clean_tid = (target_id or "").strip()
        if clean_tid and clean_tid in self._protected_target_ids:
            raise PermissionDeniedError(
                redact_cdp_tokens(f"Protected user tab cannot be accessed: {clean_tid!r}"),
                code="PROTECTED_USER_TAB",
                details={"target_id": clean_tid, "code": "PROTECTED_USER_TAB"},
            )

    def engage_kill_switch(self, reason: str = "kill switch engaged") -> None:
        """Immediately halt all future CDP registrations and dispatches."""
        self._killed = True
        self._kill_reason = reason

    def reset_kill_switch(self) -> None:
        """Clear the internal kill switch flag."""
        self._killed = False
        self._kill_reason = ""

    def _assert_not_killed(self) -> None:
        """Fail-closed kill switch check.

        If an external kill-switch predicate raises, treat it as engaged and
        raise :class:`KillSwitchError`.
        """
        if self._killed:
            raise KillSwitchError(
                self._kill_reason or "CDP channel kill switch is engaged",
                details={"source": "internal"},
            )
        if self._external_kill_switch is not None:
            try:
                engaged = bool(self._external_kill_switch())
            except Exception as exc:
                raise KillSwitchError(
                    f"CDP kill switch check failed closed: {exc}",
                    details={"source": "external_error"},
                ) from exc
            if engaged:
                raise KillSwitchError(
                    "CDP channel halted by external kill switch",
                    details={"source": "external"},
                )

    def register_tab(
        self,
        target_id: str,
        session_id: str,
        origin: str,
        *,
        title: str = "",
        url: str = "",
    ) -> CDPTabSession:
        """Register an allowlisted tab binding ``target_id`` <-> ``session_id``."""
        self._assert_not_killed()
        self._assert_target_not_protected(target_id)
        self._allowlist.check_target(target_id, origin)

        clean_tid = target_id.strip()
        clean_sid = (session_id or "").strip()
        if not clean_sid:
            raise PermissionDeniedError(
                "CDP session_id must be non-empty",
                details={"target_id": clean_tid},
            )

        session = CDPTabSession(
            target_id=clean_tid,
            session_id=clean_sid,
            origin=_normalize_origin(origin),
            title=title,
            url=url,
        )
        old_sid = self._target_to_session.get(clean_tid)
        if old_sid and old_sid != clean_sid:
            self._sessions.pop(old_sid, None)
            self._inert_blank_sessions.discard(old_sid)
        self._inert_blank_sessions.discard(clean_sid)
        self._sessions[clean_sid] = session
        self._target_to_session[clean_tid] = clean_sid
        _emit_ghost_hands_decision_effect(
            action="register_tab",
            consumer_id="ghost_hands.cdp_channel.tab_registry_consumer",
            activation_mechanism="fractalpus/ghost_hands/cdp_channel.py:CDPChannelManager.register_tab",
            before=f"unregistered:{clean_tid}",
            after=f"registered:{clean_sid}",
            receipt_id=f"reg:{clean_tid}:{clean_sid}",
            effective=True,
        )
        return session

    def _pop_session(self, session_id: str) -> CDPTabSession | None:
        self._inert_blank_sessions.discard(session_id)
        session = self._sessions.pop(session_id, None)
        if session is not None and self._target_to_session.get(session.target_id) == session_id:
            self._target_to_session.pop(session.target_id, None)
        return session

    async def _close_target_best_effort(self, session: CDPTabSession, *, timeout: float = 5.0) -> None:
        if not self._allow_user_tabs and session.target_id.strip() in self._protected_target_ids:
            logger.warning(
                "Refusing Target.closeTarget for protected user tab target_id=%s session_id=%s",
                session.target_id,
                session.session_id,
            )
            return
        cmd_id = next(self._id_counter)
        payload: dict[str, Any] = {
            "id": cmd_id,
            "method": "Target.closeTarget",
            "params": {"targetId": session.target_id},
        }
        try:
            response = await asyncio.wait_for(self._transport.send(payload), timeout=timeout)
            if isinstance(response, dict) and "error" in response:
                logger.warning(
                    "Target.closeTarget returned error for target_id=%s session_id=%s: %s",
                    session.target_id,
                    session.session_id,
                    redact_cdp_value(response["error"]),
                )
        except Exception as exc:
            logger.warning(
                "Target.closeTarget failed for target_id=%s session_id=%s: %s",
                session.target_id,
                session.session_id,
                redact_cdp_tokens(str(exc)),
            )

    def _on_close_task_done(self, task: asyncio.Task[None], session: CDPTabSession) -> None:
        self._close_tasks.discard(task)
        if task.cancelled():
            logger.debug(
                "Target.closeTarget task cancelled for target_id=%s session_id=%s",
                session.target_id,
                session.session_id,
            )
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(
                "Target.closeTarget background task failed for target_id=%s session_id=%s: %s",
                session.target_id,
                session.session_id,
                exc,
            )

    def unregister_tab(self, session_id: str) -> CDPTabSession | None:
        """Remove a registered tab session and best-effort close its target."""
        session = self._pop_session(session_id)
        if session is not None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                logger.debug(
                    "No running event loop to send Target.closeTarget for target_id=%s session_id=%s",
                    session.target_id,
                    session.session_id,
                )
            else:
                task = loop.create_task(self._close_target_best_effort(session, timeout=5.0))
                self._close_tasks.add(task)
                task.add_done_callback(lambda t, s=session: self._on_close_task_done(t, s))
        return session

    async def close_tab(self, session_id: str, *, timeout: float = 5.0) -> CDPTabSession | None:
        """Unregister a tab session and await ``Target.closeTarget`` with *timeout*."""
        session = self._pop_session(session_id)
        if session is not None:
            await self._close_target_best_effort(session, timeout=timeout)
        return session

    def list_tabs(self) -> tuple[CDPTabSession, ...]:
        """Return an immutable snapshot of all registered tab sessions."""
        return tuple(self._sessions.values())

    def _get_session(self, session_id: str) -> CDPTabSession:
        session = self._sessions.get(session_id)
        if session is None:
            raise PermissionDeniedError(
                f"Unknown CDP session_id: {session_id!r}",
                details={"session_id": session_id},
            )
        return session

    def resolve_session_id(self, target_id: str) -> str:
        """Return the ``session_id`` bound to *target_id*."""
        sid = self._target_to_session.get(target_id)
        if sid is None or sid not in self._sessions:
            raise PermissionDeniedError(
                f"Unknown CDP target_id: {target_id!r}",
                details={"target_id": target_id},
            )
        return sid

    @staticmethod
    def _extract_result_field(
        resp: Any, key: str, err_msg: str, details: dict[str, Any] | None = None
    ) -> str:
        result = resp.get("result") if isinstance(resp, dict) else None
        val = str(result.get(key) or "").strip() if isinstance(result, dict) else ""
        if not val:
            raise BridgeError(err_msg, details=details)
        return val

    async def _send_payload(
        self,
        payload: dict[str, Any],
        *,
        method: str,
        timeout: float | None,
        extra_details: dict[str, Any] | None = None,
        err_prefix: str = "CDP transport failure",
    ) -> dict[str, Any]:
        base_details: dict[str, Any] = {**(extra_details or {}), "method": method}
        try:
            coro = self._transport.send(payload)
            response = await asyncio.wait_for(coro, timeout=timeout) if timeout is not None else await coro
        except (KillSwitchError, BlockedOriginError, PermissionDeniedError, BridgeError):
            raise
        except Exception as exc:
            raise BridgeError(
                redact_cdp_tokens(f"{err_prefix}: {exc}"),
                details=redact_cdp_value(base_details),
            ) from exc
        if isinstance(response, dict) and "error" in response:
            err = response["error"]
            raise BridgeError(
                redact_cdp_tokens(f"CDP command {method!r} returned error: {err}"),
                details=redact_cdp_value({**base_details, "cdp_error": err}),
            )
        return response

    async def send_command(
        self, session_id: str, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None
    ) -> dict[str, Any]:
        """Send a single CDP command scoped strictly to *session_id*."""
        self._assert_not_killed()
        self._assert_method_allowed(method)
        session = self._get_session(session_id)
        self._assert_target_not_protected(session.target_id)
        if session.session_id in self._inert_blank_sessions:
            self._allowlist._check_target_id(session.target_id)
            if method == "Page.navigate":
                self._allowlist.check_target(session.target_id, str((params or {}).get("url") or ""))
        else:
            self._allowlist.check_target(session.target_id, session.origin)
        payload: dict[str, Any] = {
            "id": next(self._id_counter),
            "sessionId": session.session_id,
            "method": method,
            "params": dict(params) if params is not None else {},
        }
        return await self._send_payload(
            payload, method=method, timeout=timeout,
            extra_details={"session_id": session.session_id, "target_id": session.target_id},
            err_prefix=f"CDP transport failure for session {session.session_id}",
        )

    async def _send_browser_command(
        self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 10.0
    ) -> dict[str, Any]:
        """Send a browser-level CDP command (without ``sessionId``)."""
        self._assert_not_killed()
        self._assert_method_allowed(method)
        if method.startswith("Target.") and isinstance(params, dict):
            tid = params.get("targetId")
            if isinstance(tid, str) and tid.strip():
                self._assert_target_not_protected(tid)
        payload: dict[str, Any] = {
            "id": next(self._id_counter),
            "method": method,
            "params": dict(params) if params is not None else {},
        }
        return await self._send_payload(
            payload, method=method, timeout=timeout,
            err_prefix=f"CDP browser transport failure for {method!r}",
        )

    async def _close_unregistered_target(self, target_id: str, origin: str, url: str, timeout: float) -> None:
        await self._close_target_best_effort(
            CDPTabSession(target_id=target_id, session_id="", origin=origin, url=url),
            timeout=min(timeout, 5.0),
        )

    async def attach_target(
        self, target_id: str, origin: str, *, title: str = "", url: str = "", timeout: float = 10.0
    ) -> CDPTabSession:
        """Attach a flattened CDP session to an existing allowlisted *target_id*."""
        self._assert_not_killed()
        self._assert_target_not_protected(target_id)
        self._allowlist.check_target(target_id, origin)
        clean_tid = target_id.strip()
        resp = await self._send_browser_command(
            "Target.attachToTarget", {"targetId": clean_tid, "flatten": True}, timeout=timeout
        )
        session_id = self._extract_result_field(
            resp, "sessionId",
            f"Target.attachToTarget did not return sessionId for target {clean_tid!r}",
            details={"target_id": clean_tid},
        )
        return self.register_tab(clean_tid, session_id, origin, title=title, url=url or origin)

    async def create_tab(
        self,
        url: str = "about:blank",
        *,
        origin: str | None = None,
        browser_context_id: str | None = None,
        background: bool = True,
        new_window: bool = False,
        timeout: float = 10.0,
    ) -> CDPTabSession:
        """Create a target tab, attach a flattened session, and register it."""
        self._assert_not_killed()
        is_inert_blank = url == "about:blank" and origin is None
        check_origin = origin if origin is not None else url
        if not is_inert_blank:
            self._allowlist._check_origin(check_origin)
        create_params: dict[str, Any] = {"url": url, "background": background, "newWindow": new_window}
        if browser_context_id is not None:
            create_params["browserContextId"] = browser_context_id
        create_resp = await self._send_browser_command("Target.createTarget", create_params, timeout=timeout)
        target_id = self._extract_result_field(create_resp, "targetId", "Target.createTarget did not return targetId")
        if is_inert_blank:
            try:
                self._allowlist._check_target_id(target_id)
            except Exception:
                await self._close_unregistered_target(target_id, "about:blank", "about:blank", timeout)
                raise
            attach_resp = await self._send_browser_command(
                "Target.attachToTarget", {"targetId": target_id, "flatten": True}, timeout=timeout
            )
            try:
                session_id = self._extract_result_field(
                    attach_resp, "sessionId",
                    f"Target.attachToTarget did not return sessionId for target {target_id!r}",
                    details={"target_id": target_id},
                )
            except BridgeError:
                await self._close_unregistered_target(target_id, "about:blank", "about:blank", timeout)
                raise
            session = CDPTabSession(target_id=target_id, session_id=session_id, origin="about:blank", title="", url="about:blank")
            old_sid = self._target_to_session.get(target_id)
            if old_sid and old_sid != session_id:
                self._sessions.pop(old_sid, None)
                self._inert_blank_sessions.discard(old_sid)
            self._sessions[session_id] = session
            self._target_to_session[target_id] = session_id
            self._inert_blank_sessions.add(session_id)
            return session
        try:
            self._allowlist.check_target(target_id, check_origin)
        except Exception:
            await self._close_unregistered_target(target_id, _normalize_origin(check_origin), url, timeout)
            raise
        return await self.attach_target(target_id, check_origin, url=url, timeout=timeout)

    async def navigate(
        self,
        session_id: str,
        url: str,
        *,
        wait_until_complete: bool = True,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        """Validate *url* against the allowlist, navigate *session_id*, and optionally wait."""
        self._assert_not_killed()
        session = self._get_session(session_id)
        self._allowlist.check_target(session.target_id, url)

        self._inert_blank_sessions.discard(session.session_id)
        updated = CDPTabSession(
            target_id=session.target_id,
            session_id=session.session_id,
            origin=_normalize_origin(url),
            title=session.title,
            url=url,
        )
        self._sessions[session.session_id] = updated

        nav_resp = await self.send_command(
            session.session_id,
            "Page.navigate",
            {"url": url},
            timeout=timeout,
        )
        if wait_until_complete:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                ready = await self.evaluate(
                    session.session_id,
                    "document.readyState",
                    return_by_value=True,
                    timeout=max(0.1, deadline - time.monotonic()),
                )
                if ready is None or ready == "complete":
                    break
                await asyncio.sleep(0.05)
        _emit_ghost_hands_decision_effect(
            action="navigate",
            consumer_id="ghost_hands.cdp_channel.navigation_consumer",
            activation_mechanism="fractalpus/ghost_hands/cdp_channel.py:CDPChannelManager.navigate",
            before=f"origin:{session.origin}",
            after=f"origin:{updated.origin}",
            receipt_id=f"nav:{session.target_id}",
            effective=True,
        )
        return nav_resp

    async def evaluate(
        self,
        session_id: str,
        expression: str,
        *,
        await_promise: bool = False,
        return_by_value: bool = True,
        timeout: float = 10.0,
    ) -> Any:
        """Evaluate JavaScript *expression* inside *session_id* and return its value."""
        resp = await self.send_command(
            session_id,
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": await_promise,
                "returnByValue": return_by_value,
            },
            timeout=timeout,
        )
        result_container = resp.get("result") if isinstance(resp, dict) else None
        if not isinstance(result_container, dict):
            return None
        if "exceptionDetails" in result_container:
            details = result_container["exceptionDetails"]
            raise BridgeError(
                f"CDP Runtime.evaluate exception: {details}",
                details={"session_id": session_id, "exception": details},
            )
        inner = result_container.get("result")
        if not isinstance(inner, dict):
            return None
        if return_by_value:
            return inner.get("value")
        return inner

    async def get_full_ax_tree(
        self,
        session_id: str,
        *,
        depth: int | None = None,
        timeout: float = 10.0,
    ) -> list[dict[str, Any]]:
        """Retrieve the full accessibility tree nodes for *session_id*."""
        params: dict[str, Any] = {}
        if depth is not None:
            params["depth"] = depth
        resp = await self.send_command(
            session_id,
            "Accessibility.getFullAXTree",
            params,
            timeout=timeout,
        )
        result = resp.get("result") if isinstance(resp, dict) else None
        nodes = result.get("nodes") if isinstance(result, dict) else None
        return list(nodes) if isinstance(nodes, list) else []

    async def capture_screenshot(
        self,
        session_id: str,
        *,
        fmt: str = "png",
        quality: int | None = None,
        full_page: bool = False,
        timeout: float = 10.0,
    ) -> bytes:
        """Capture a screenshot from *session_id* and return raw image bytes."""
        params: dict[str, Any] = {"format": fmt}
        if quality is not None:
            params["quality"] = quality
        if full_page:
            params["captureBeyondViewport"] = True
        resp = await self.send_command(
            session_id,
            "Page.captureScreenshot",
            params,
            timeout=timeout,
        )
        result = resp.get("result") if isinstance(resp, dict) else None
        data_b64 = result.get("data", "") if isinstance(result, dict) else ""
        if not isinstance(data_b64, str):
            return b""
        return base64.b64decode(data_b64)

    async def click_point(
        self, session_id: str, x: float, y: float, *, button: str = "left", click_count: int = 1, timeout: float = 5.0
    ) -> None:
        """Dispatch cursor-free CDP mouse press and release events at ``(x, y)``."""
        base = {"x": x, "y": y, "button": button, "clickCount": click_count}
        for event_type in ("mousePressed", "mouseReleased"):
            await self.send_command(session_id, "Input.dispatchMouseEvent", {"type": event_type, **base}, timeout=timeout)

    async def insert_text(self, session_id: str, text: str, *, timeout: float = 5.0) -> None:
        """Insert *text* into the focused element of *session_id* via CDP."""
        await self.send_command(session_id, "Input.insertText", {"text": text}, timeout=timeout)

    async def press_key(
        self, session_id: str, key: str, *, code: str = "", key_code: int = 0, modifiers: int = 0, timeout: float = 5.0
    ) -> None:
        """Dispatch CDP ``keyDown`` and ``keyUp`` events to *session_id*."""
        base: dict[str, Any] = {"key": key, "modifiers": modifiers}
        if code:
            base["code"] = code
        if key_code:
            base["windowsVirtualKeyCode"] = base["nativeVirtualKeyCode"] = key_code
        for event_type in ("keyDown", "keyUp"):
            await self.send_command(session_id, "Input.dispatchKeyEvent", {"type": event_type, **base}, timeout=timeout)

    async def scroll(
        self, session_id: str, x: float, y: float, *, delta_x: float = 0.0, delta_y: float = 300.0, timeout: float = 5.0
    ) -> None:
        """Dispatch a cursor-free CDP ``mouseWheel`` event at ``(x, y)``."""
        await self.send_command(
            session_id, "Input.dispatchMouseEvent",
            {"type": "mouseWheel", "x": x, "y": y, "deltaX": delta_x, "deltaY": delta_y},
            timeout=timeout,
        )

    async def send_to_target(
        self,
        target_id: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Resolve *target_id* to its ``sessionId`` and dispatch *method*."""
        self._assert_not_killed()
        session_id = self.resolve_session_id(target_id)
        return await self.send_command(session_id, method, params, timeout=timeout)

    async def dispatch_batch(
        self,
        commands: Sequence[CDPCommand],
        *,
        return_exceptions: bool = False,
    ) -> list[dict[str, Any] | BaseException]:
        """Dispatch multiple tab commands concurrently without focus steal."""
        self._assert_not_killed()
        tasks = [
            self.send_command(
                cmd.session_id,
                cmd.method,
                cmd.params,
                timeout=cmd.timeout,
            )
            for cmd in commands
        ]
        results = await asyncio.gather(*tasks, return_exceptions=return_exceptions)
        err_count = sum(1 for r in results if isinstance(r, BaseException))
        ok_count = len(results) - err_count
        _emit_ghost_hands_decision_effect(
            action="dispatch_batch",
            consumer_id="ghost_hands.cdp_channel.batch_dispatch_consumer",
            activation_mechanism="fractalpus/ghost_hands/cdp_channel.py:CDPChannelManager.dispatch_batch",
            before=f"queued:{len(commands)}",
            after=f"ok:{ok_count},errors:{err_count}",
            receipt_id=f"batch:{len(commands)}:{ok_count}",
            effective=ok_count > 0,
        )
        return list(results)


_CHROMIUM_COMMANDS = (
    "chrome.exe",
    "msedge.exe",
    "chromium",
    "google-chrome",
)

_WINDOWS_CHROMIUM_PATHS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)

_DEVTOOLS_WS_RE = re.compile(r"DevTools listening on (ws://127\.0\.0\.1:(\d+)\S*)")


def find_chromium_executable() -> str | None:
    """Auto-locate a local Chromium, Chrome, or Edge executable."""
    for name in _CHROMIUM_COMMANDS:
        found = shutil.which(name)
        if found:
            return found
    for candidate in _WINDOWS_CHROMIUM_PATHS:
        if os.path.isfile(candidate):
            return candidate
    return None


def has_websockets() -> bool:
    """Return True if the optional ``websockets`` package is importable."""
    return importlib.util.find_spec("websockets") is not None


class OwnedBrowser:
    """Context-managed Chromium subprocess with isolated or persistent profile."""

    def __init__(
        self,
        executable: str | None = None,
        *,
        headless: bool = True,
        startup_timeout: float = 15.0,
        extra_args: Sequence[str] = (),
        user_data_dir: Path | str | None = None,
        preserve_profile: bool = False,
        enable_extensions: bool = False,
        enable_gpu: bool = False,
        visible: bool = False,
        window_position: tuple[int, int] | None = None,
        disk_cache_size_bytes: int = DEFAULT_DISK_CACHE_SIZE_BYTES,
    ) -> None:
        exe = executable or find_chromium_executable()
        if not exe:
            raise BridgeError("No Chromium/Chrome/Edge executable found on this host")
        self._executable = exe
        self._headless = headless
        self._startup_timeout = startup_timeout
        self._extra_args = tuple(extra_args)
        self._preserve_profile = preserve_profile
        self._enable_extensions = enable_extensions
        self._enable_gpu = enable_gpu
        self._visible = visible
        self._window_position = window_position
        self._disk_cache_size_bytes = disk_cache_size_bytes

        if user_data_dir is not None:
            self.user_data_dir = Path(user_data_dir)
            self.user_data_dir.mkdir(parents=True, exist_ok=True)
        else:
            self.user_data_dir = Path(tempfile.mkdtemp(prefix="fractalpus_cdp_"))
        self._profile_lock = ProfileDirectoryLock(self.user_data_dir)
        self._job_object = WindowsJobObject()
        self.launch_args: tuple[str, ...] = ()
        self._proc: subprocess.Popen[str] | None = None
        self.pid: int | None = None
        self.port: int | None = None
        self.debug_url: str = ""
        self.browser_ws_url: str = ""
        self._stderr_lines: list[str] = []
        self._stderr_lock = threading.Lock()
        self._stderr_thread: threading.Thread | None = None
        self._closed = False

        try:
            self._start()
        except Exception:
            self.close()
            raise

    def _read_stderr(self, stream: Any) -> None:
        try:
            for line in iter(stream.readline, ""):
                with self._stderr_lock:
                    self._stderr_lines.append(line)
        except Exception as exc:
            logger.debug("OwnedBrowser stderr reader stopped: %s", exc)

    def _discover_port(self) -> int | None:
        active_port_file = self.user_data_dir / "DevToolsActivePort"
        if active_port_file.is_file():
            try:
                first_line = active_port_file.read_text(encoding="utf-8").splitlines()[0].strip()
                if first_line.isdigit():
                    return int(first_line)
            except (OSError, IndexError, ValueError) as exc:
                logger.debug("Failed reading DevToolsActivePort: %s", exc)
        with self._stderr_lock:
            for line in self._stderr_lines:
                match = _DEVTOOLS_WS_RE.search(line)
                if match:
                    return int(match.group(2))
        return None

    def _http_get_json(self, path: str, *, method: str = "GET") -> Any:
        url = f"{self.debug_url}{path}"
        req = urllib.request.Request(url, method=method)
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _start(self) -> None:
        self._profile_lock.acquire()
        self._profile_lock.unlink_stale_devtools_active_port()

        window_args: list[str] = []
        if self._headless and not self._visible:
            window_args.append("--headless=new")
        elif self._window_position is not None:
            window_args.append(f"--window-position={self._window_position[0]},{self._window_position[1]}")
        elif not self._visible:
            window_args.append("--window-position=-32000,-32000")

        args = [
            self._executable,
            f"--user-data-dir={self.user_data_dir}",
            "--remote-debugging-port=0",
            "--no-first-run",
            "--no-default-browser-check",
            *CHROMIUM_ANTI_THROTTLING_FLAGS,
            f"--disk-cache-size={self._disk_cache_size_bytes}",
            *(("--disable-gpu",) if not self._enable_gpu else ()),
            *(("--disable-extensions",) if not self._enable_extensions else ()),
            *(
                ("--no-sandbox", "--disable-dev-shm-usage")
                if sys.platform.startswith("linux")
                else ()
            ),
            *window_args,
            *self._extra_args,
            "about:blank",
        ]
        self.launch_args = tuple(args)
        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = _CREATE_NO_WINDOW
        if (
            not self._headless
            and not self._visible
            and sys.platform == "win32"
            and hasattr(subprocess, "STARTUPINFO")
        ):
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 4  # SW_SHOWNOACTIVATE
            popen_kwargs["startupinfo"] = si
        self._proc = subprocess.Popen(args, **popen_kwargs)
        self.pid = self._proc.pid
        self._job_object.assign_process(self._proc)
        _register_browser_pid(self.pid, executable=self._executable)
        if self._proc.stderr is not None:
            self._stderr_thread = threading.Thread(
                target=self._read_stderr,
                args=(self._proc.stderr,),
                daemon=True,
            )
            self._stderr_thread.start()

        deadline = time.monotonic() + self._startup_timeout
        last_error: str = ""
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                with self._stderr_lock:
                    tail = "".join(self._stderr_lines[-20:])
                raise BridgeError(
                    redact_cdp_tokens(
                        f"Owned browser exited early with code {self._proc.returncode}: {tail.strip()}"
                    )
                )
            port = self._discover_port()
            if port is not None:
                self.port = port
                self.debug_url = f"http://127.0.0.1:{port}"
                try:
                    version = self._http_get_json("/json/version")
                    ws_url = version.get("webSocketDebuggerUrl") if isinstance(version, dict) else None
                    if ws_url:
                        self.browser_ws_url = str(ws_url)
                        return
                except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                    last_error = str(exc)
            time.sleep(0.05)

        raise BridgeError(
            f"Owned browser did not expose CDP endpoint within {self._startup_timeout}s"
            + (f" ({last_error})" if last_error else "")
        )

    def list_targets(self) -> list[dict[str, Any]]:
        """List CDP targets exposed by ``/json/list``."""
        data = self._http_get_json("/json/list")
        return list(data) if isinstance(data, list) else []

    def new_target(self, url: str = "about:blank") -> dict[str, Any]:
        """Open a new target tab via ``/json/new``."""
        encoded = urllib.parse.quote(url, safe="")
        data = self._http_get_json(f"/json/new?{encoded}", method="PUT")
        if not isinstance(data, dict):
            raise BridgeError(f"Unexpected /json/new response: {data!r}")
        return data

    def close(self) -> None:
        """Deterministically terminate the owned browser PID and delete its profile dir."""
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        errors: list[str] = []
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
            errors.append(f"owned browser PID {self.pid} still running after close")
        if proc is not None and proc.stderr is not None:
            try:
                proc.stderr.close()
            except Exception as exc:
                logger.debug("Failed closing owned browser stderr stream: %s", exc)
        if self.pid is not None:
            _unregister_browser_pid(self.pid)
        self._job_object.terminate()
        self._job_object.close()
        self._profile_lock.release()
        if not self._preserve_profile:
            shutil.rmtree(self.user_data_dir, ignore_errors=True)
        if errors:
            raise BridgeError("; ".join(errors))

    def __enter__(self) -> OwnedBrowser:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def _is_oversized_frame_error(exc: BaseException) -> bool:
    name = type(exc).__name__.lower()
    msg = str(exc).lower()
    return (
        "payloadtoobig" in name
        or "too big" in msg
        or "exceeds limit" in msg
        or "max_size" in msg
        or "frame size" in msg
    )


class WebSocketCDPTransport:
    """Async pipelined WebSocket transport implementing :class:`CDPTransport`."""

    def __init__(
        self,
        ws_url: str,
        *,
        connect_timeout: float = 10.0,
        command_timeout: float = 10.0,
        event_handler: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.ws_url = ws_url
        self._connect_timeout = connect_timeout
        self._command_timeout = command_timeout
        self._event_handler = event_handler
        self._ws: Any = None
        self._write_lock = asyncio.Lock()
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._reader_task: asyncio.Task[None] | None = None

    def _fail_all_pending(self, exc: BaseException) -> None:
        pending = list(self._pending.items())
        self._pending.clear()
        for _, fut in pending:
            if not fut.done():
                fut.set_exception(exc)

    def _ensure_reader_started(self) -> None:
        if self._ws is None:
            return
        if self._reader_task is None or self._reader_task.done():
            ws = self._ws
            self._reader_task = asyncio.get_running_loop().create_task(self._reader_loop(ws))

    async def _reader_loop(self, ws: Any) -> None:
        terminal_error: BridgeError | None = None
        try:
            while True:
                raw = await ws.recv()
                msg = json.loads(raw)
                if not isinstance(msg, dict):
                    continue
                if "id" in msg:
                    msg_id = msg.get("id")
                    fut = self._pending.pop(msg_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                elif "method" in msg and self._event_handler is not None:
                    try:
                        self._event_handler(msg)
                    except Exception as exc:
                        logger.warning(
                            "CDP event_handler failed for method=%s: %s",
                            msg.get("method"),
                            exc,
                        )
        except asyncio.CancelledError:
            terminal_error = BridgeError("WebSocket CDP reader task cancelled")
            raise
        except Exception as exc:
            if _is_oversized_frame_error(exc):
                terminal_error = BridgeError(
                    f"WebSocket CDP frame exceeded MAX_WS_FRAME_BYTES ({MAX_WS_FRAME_BYTES}): {exc}",
                    details={"max_ws_frame_bytes": MAX_WS_FRAME_BYTES},
                )
            else:
                terminal_error = BridgeError(f"WebSocket CDP reader failed: {exc}")
        finally:
            if self._ws is ws:
                self._ws = None
            if terminal_error is None:
                terminal_error = BridgeError("WebSocket CDP connection closed")
            self._fail_all_pending(terminal_error)

    async def connect(self) -> None:
        """Establish the underlying WebSocket connection and start the reader loop."""
        if self._ws is not None:
            self._ensure_reader_started()
            return
        try:
            from websockets.asyncio.client import connect as ws_connect  # type: ignore[import-not-found]
        except ImportError:
            try:
                from websockets import connect as ws_connect  # type: ignore[import-not-found]
            except ImportError as exc:
                raise BridgeError(
                    "The 'websockets' package is required for WebSocketCDPTransport"
                ) from exc
        self._ws = await asyncio.wait_for(
            ws_connect(self.ws_url, max_size=MAX_WS_FRAME_BYTES),
            timeout=self._connect_timeout,
        )
        self._ensure_reader_started()

    async def close(self) -> None:
        """Close the WebSocket connection, cancel the reader task, and fail pending futures."""
        ws = self._ws
        self._ws = None
        reader_task = self._reader_task
        self._reader_task = None
        self._fail_all_pending(BridgeError("WebSocket CDP transport closed"))
        if reader_task is not None and not reader_task.done():
            reader_task.cancel()
            try:
                await reader_task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.debug("WebSocket CDP reader task exited with error on close: %s", exc)
        if ws is not None:
            try:
                await ws.close()
            except Exception as exc:
                logger.debug("WebSocket close failed: %s", exc)

    async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Send a CDP JSON command and await its correlated response without HOL blocking."""
        if self._ws is None or self._reader_task is None or self._reader_task.done():
            await self.connect()
        assert self._ws is not None
        raw_id = payload.get("id")
        if not isinstance(raw_id, int):
            raise BridgeError(f"CDP command payload must have an integer 'id', got {raw_id!r}")
        cmd_id = raw_id
        if cmd_id in self._pending:
            raise BridgeError(f"Duplicate in-flight CDP command id: {cmd_id}")

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[cmd_id] = fut
        try:
            serialized = json.dumps(payload)
            async with self._write_lock:
                ws = self._ws
                if ws is None:
                    raise BridgeError("WebSocket CDP connection closed before send")
                try:
                    await ws.send(serialized)
                except BridgeError:
                    raise
                except Exception as exc:
                    if _is_oversized_frame_error(exc):
                        raise BridgeError(
                            f"WebSocket CDP outbound frame exceeded MAX_WS_FRAME_BYTES ({MAX_WS_FRAME_BYTES}): {exc}",
                            details={"max_ws_frame_bytes": MAX_WS_FRAME_BYTES},
                        ) from exc
                    raise BridgeError(f"WebSocket CDP send failed: {exc}") from exc
            return await asyncio.wait_for(fut, timeout=self._command_timeout)
        finally:
            self._pending.pop(cmd_id, None)
            if not fut.done():
                fut.cancel()

    async def __aenter__(self) -> WebSocketCDPTransport:
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()


def _validate_loopback_ws_endpoint(ws_url: str) -> str:
    """Validate that *ws_url* targets a loopback ``ws``/``wss`` endpoint (ports 1..65535)."""
    raw = (ws_url or "").strip()
    display = redact_cdp_tokens(raw)
    parsed = urlparse(raw)
    if parsed.scheme not in ("ws", "wss"):
        raise BlockedOriginError(
            f"Unsupported CDP WebSocket URL scheme: {parsed.scheme!r}",
            details={"ws_url": display},
        )
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise BlockedOriginError(
            f"CDP WebSocket pool is restricted to loopback hosts {sorted(_LOOPBACK_HOSTS)}, got {host!r}",
            details={"ws_url": display, "host": host},
        )
    try:
        port = int(parsed.port if parsed.port is not None else (443 if parsed.scheme == "wss" else 80))
    except ValueError as exc:
        raise BlockedOriginError(
            f"Invalid port in CDP WebSocket URL: {display!r}",
            details={"ws_url": display},
        ) from exc
    if not (1 <= port <= 65535):
        raise BlockedOriginError(
            f"CDP WebSocket port out of valid range (1..65535): {port}",
            details={"ws_url": display, "port": port},
        )
    return raw


@dataclass
class _PooledCDPEntry:
    ws_url: str
    transport: WebSocketCDPTransport
    created_at: float
    last_used_at: float
    reuse_count: int = 0


class PersistentCDPPool:
    """Thread-safe keep-alive pool for loopback CDP WebSocket transports.

    Enforces loopback-only URLs (``127.0.0.1``, ``::1``, ``localhost``) and has
    ZERO invented connection caps (``max_connections: None``).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, _PooledCDPEntry] = {}
        self._creates = 0
        self._reuses = 0
        self._evictions = 0

    def get(self, ws_url: str) -> WebSocketCDPTransport | None:
        """Return a pooled transport for *ws_url* if present."""
        normalized = _validate_loopback_ws_endpoint(ws_url)
        with self._lock:
            entry = self._entries.get(normalized)
            if entry is None:
                return None
            entry.last_used_at = time.monotonic()
            return entry.transport

    def acquire(
        self,
        ws_url: str,
        *,
        transport_factory: Callable[[str], WebSocketCDPTransport] | None = None,
        connect_timeout: float = 10.0,
        command_timeout: float = 10.0,
        event_handler: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[WebSocketCDPTransport, bool]:
        """Return ``(transport, reused)`` for a validated loopback *ws_url*."""
        normalized = _validate_loopback_ws_endpoint(ws_url)
        now = time.monotonic()
        with self._lock:
            existing = self._entries.get(normalized)
            if existing is not None:
                existing.last_used_at = now
                existing.reuse_count += 1
                self._reuses += 1
                return existing.transport, True
            transport = (
                transport_factory(normalized)
                if transport_factory is not None
                else WebSocketCDPTransport(
                    normalized,
                    connect_timeout=connect_timeout,
                    command_timeout=command_timeout,
                    event_handler=event_handler,
                )
            )
            self._entries[normalized] = _PooledCDPEntry(
                ws_url=normalized,
                transport=transport,
                created_at=now,
                last_used_at=now,
            )
            self._creates += 1
            return transport, False

    async def aacquire(
        self,
        ws_url: str,
        *,
        transport_factory: Callable[[str], WebSocketCDPTransport] | None = None,
        connect_timeout: float = 10.0,
        command_timeout: float = 10.0,
        event_handler: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[WebSocketCDPTransport, bool]:
        """Acquire and ensure connected; evict and recreate once on stale transport."""
        transport, reused = self.acquire(
            ws_url,
            transport_factory=transport_factory,
            connect_timeout=connect_timeout,
            command_timeout=command_timeout,
            event_handler=event_handler,
        )
        try:
            await transport.connect()
            return transport, reused
        except Exception:
            if not reused:
                await self.aevict(ws_url)
                raise
            await self.aevict(ws_url)
            fresh, _ = self.acquire(
                ws_url,
                transport_factory=transport_factory,
                connect_timeout=connect_timeout,
                command_timeout=command_timeout,
                event_handler=event_handler,
            )
            try:
                await fresh.connect()
            except Exception:
                await self.aevict(ws_url)
                raise
            return fresh, False

    def evict(self, ws_url: str) -> WebSocketCDPTransport | None:
        """Remove and return the pooled transport for *ws_url*, if any."""
        normalized = _validate_loopback_ws_endpoint(ws_url)
        with self._lock:
            entry = self._entries.pop(normalized, None)
            if entry is None:
                return None
            self._evictions += 1
            return entry.transport

    async def aevict(self, ws_url: str) -> bool:
        """Evict *ws_url* and close its underlying WebSocket transport."""
        transport = self.evict(ws_url)
        if transport is None:
            return False
        close_fn = getattr(transport, "close", None)
        if callable(close_fn):
            try:
                await close_fn()
            except Exception as exc:
                logger.debug("PersistentCDPPool.aevict close failed: %s", redact_cdp_tokens(str(exc)))
        return True

    def list_endpoints(self) -> tuple[str, ...]:
        """Return an immutable snapshot of pooled loopback WebSocket URLs."""
        with self._lock:
            return tuple(self._entries.keys())

    def stats(self) -> dict[str, Any]:
        """Return honest pool counters with zero invented connection caps."""
        with self._lock:
            return {
                "active_connections": len(self._entries),
                "creates": self._creates,
                "reuses": self._reuses,
                "evictions": self._evictions,
                "max_connections": None,
            }

    async def aclose_all(self) -> int:
        """Evict and close every pooled transport."""
        with self._lock:
            entries = list(self._entries.values())
            self._entries.clear()
            self._evictions += len(entries)
        for entry in entries:
            close_fn = getattr(entry.transport, "close", None)
            if callable(close_fn):
                try:
                    await close_fn()
                except Exception as exc:
                    logger.debug("PersistentCDPPool.aclose_all close failed: %s", redact_cdp_tokens(str(exc)))
        return len(entries)

    def close_all(self) -> int:
        """Clear pool and close transports synchronously or schedule on the running loop."""
        with self._lock:
            entries = list(self._entries.values())
            self._entries.clear()
            self._evictions += len(entries)
        if not entries:
            return 0

        async def _close_entries() -> None:
            for entry in entries:
                close_fn = getattr(entry.transport, "close", None)
                if callable(close_fn):
                    try:
                        await close_fn()
                    except Exception as exc:
                        logger.debug("PersistentCDPPool.close_all close failed: %s", redact_cdp_tokens(str(exc)))

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(_close_entries())
        else:
            loop.create_task(_close_entries())
        return len(entries)


_DEFAULT_CDP_POOL_LOCK = threading.Lock()
_DEFAULT_CDP_POOL: PersistentCDPPool | None = None


def get_persistent_cdp_pool() -> PersistentCDPPool:
    """Return the process-wide thread-safe :class:`PersistentCDPPool` instance."""
    global _DEFAULT_CDP_POOL
    with _DEFAULT_CDP_POOL_LOCK:
        if _DEFAULT_CDP_POOL is None:
            _DEFAULT_CDP_POOL = PersistentCDPPool()
        return _DEFAULT_CDP_POOL


def probe_rendered_browser() -> tuple[bool, str]:
    """Check whether a rendered browser backend (CDP Chromium or playwright) is available."""
    if find_chromium_executable() and has_websockets():
        return True, "cdp_chromium"
    try:
        if importlib.util.find_spec("playwright.sync_api") is not None:
            return True, "playwright"
    except (ImportError, ModuleNotFoundError, ValueError):
        pass
    return False, "no_rendered_browser"


async def _capture_rendered_page_cdp_async(
    target_url: str, *, selector: str | None = None, width: int = 1280, height: int = 720, timeout: float = 15.0
) -> dict[str, Any]:
    with OwnedBrowser(headless=True, startup_timeout=timeout) as browser:
        target_id = str(browser.new_target("about:blank")["id"])
        async with WebSocketCDPTransport(browser.browser_ws_url, connect_timeout=timeout) as transport:
            manager = CDPChannelManager(transport, allowlist=TargetAllowlist(allow_all_origins=True))
            session = await manager.attach_target(target_id, target_url, url=target_url, timeout=timeout)
            sid = session.session_id
            await manager.send_command(sid, "Page.enable", timeout=timeout)
            await manager.send_command(
                sid, "Emulation.setDeviceMetricsOverride",
                {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
                timeout=timeout,
            )
            await manager.send_command(sid, "Page.navigate", {"url": target_url}, timeout=timeout)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if await manager.evaluate(sid, "document.readyState", return_by_value=True, timeout=timeout) == "complete":
                    break
                await asyncio.sleep(0.05)
            png_bytes = await manager.capture_screenshot(sid, fmt="png", timeout=timeout)
            sel_json = json.dumps(selector)
            js_expr = (
                f"(()=>{{const s={sel_json},els=Array.from(document.querySelectorAll("
                "s||'button,input,select,textarea,a'));return els.map(el=>{"
                "let v=true,r=[],n=el;while(n&&n.nodeType===1){const c=getComputedStyle(n),t=n.tagName.toLowerCase();"
                "if(c.display==='none'){v=false;r.push(t+':display:none');}"
                "if(c.visibility==='hidden'||c.visibility==='collapse'){v=false;r.push(t+':visibility:'+c.visibility);}"
                "if(parseFloat(c.opacity)===0){v=false;r.push(t+':opacity:0');}"
                "if(n===document.documentElement)break;n=n.parentElement;}"
                "const b=el.getBoundingClientRect();if(!(b.width>0&&b.height>0)){v=false;r.push('zero_rect');}"
                "const tag=el.tagName.toLowerCase(),id=(el.id||'').trim(),"
                "cls=(typeof el.className==='string'?el.className.trim().split(/\\s+/)[0]:'')||'';"
                "return{selector:id?('#'+id):(cls?(tag+'.'+cls):tag),tag,id,visible:v,reasons:r,"
                "rect:{x:b.x,y:b.y,width:b.width,height:b.height}};});})()"
            )
            visibility = await manager.evaluate(sid, js_expr, return_by_value=True, timeout=timeout)
            if not isinstance(visibility, list):
                visibility = []
    return {"png_bytes": png_bytes, "visibility": visibility, "backend": "cdp_chromium", "url": target_url}


def capture_rendered_page_cdp(
    html_or_url: str,
    *,
    selector: str | None = None,
    width: int = 1280,
    height: int = 720,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Capture a real rendered PNG and computed visibility states via owned CDP Chromium."""
    raw = html_or_url.strip()
    if raw.startswith(("http://", "https://")):
        _validate_loopback_http_url(raw)
        target_url = raw
    else:
        target_url = f"data:text/html;charset=utf-8,{quote(html_or_url, safe='')}"
    result = asyncio.run(
        _capture_rendered_page_cdp_async(
            target_url,
            selector=selector,
            width=width,
            height=height,
            timeout=timeout,
        )
    )
    png_bytes = result.get("png_bytes") or b""
    vis = result.get("visibility") or []
    _emit_ghost_hands_decision_effect(
        action="capture_rendered_page_cdp",
        consumer_id="ghost_hands.cdp_channel.capture_consumer",
        activation_mechanism="fractalpus/ghost_hands/cdp_channel.py:capture_rendered_page_cdp",
        before="uncaptured",
        after=f"png_bytes:{len(png_bytes)},els:{len(vis)}",
        receipt_id=f"cap:{len(png_bytes)}",
        effective=len(png_bytes) > 0,
    )
    return result


__all__ = [
    "CDPChannelManager",
    "CDPCommand",
    "CDPTabSession",
    "CDPTransport",
    "CHROMIUM_ANTI_THROTTLING_FLAGS",
    "DEFAULT_CDP_DENIED_METHOD_PATTERNS",
    "DEFAULT_DISK_CACHE_SIZE_BYTES",
    "MAX_WS_FRAME_BYTES",
    "OwnedBrowser",
    "PROFILE_LOCK_FILENAME",
    "PersistentCDPPool",
    "ProfileDirectoryLock",
    "TargetAllowlist",
    "WebSocketCDPTransport",
    "WindowsJobObject",
    "capture_rendered_page_cdp",
    "find_chromium_executable",
    "get_persistent_cdp_pool",
    "has_websockets",
    "is_cdp_method_denied",
    "probe_rendered_browser",
    "redact_cdp_tokens",
    "redact_cdp_value",
    "validate_public_web_origin",
]
