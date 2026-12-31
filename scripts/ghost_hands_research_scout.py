#!/usr/bin/env python3
"""Concurrent multi-tab CDP research scout for fractalpus.ghost_hands.cdp_channel.

Extracts compact, sanitized JSON research capsules (title, headings, text
blocks, code blocks, links, console errors) across multiple URLs in parallel
without stealing window or cursor focus.

Modes:
- ``mock``: Deterministic in-memory ``MockScoutCDPTransport`` (no browser needed).
- ``http``: Concurrent safe static HTTP fetcher.
- ``live``: Headless Chromium/Edge via ``OwnedBrowser`` +
  ``WebSocketCDPTransport`` + ``CDPChannelManager``, multiplexing flattened
  ``sessionId`` commands over a single browser-level WebSocket.
- ``ghost_hands``: Optional bridge to ``fractalpus.ghost_hands.web_swarm`` with
  graceful fallback to ``mock`` or static HTTP when unavailable.
- ``auto``: Selects the best available transport cleanly.
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import hashlib
import importlib
import importlib.util
import inspect
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

try:
    from _sibling_loader import load_sibling_module
except ImportError:
    _loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
    _spec = importlib.util.spec_from_file_location("_sibling_loader", _loader_path)
    if _spec is None or _spec.loader is None:
        raise ImportError(f"Could not load _sibling_loader from {_loader_path}")
    _loader_mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_loader_mod)
    load_sibling_module = _loader_mod.load_sibling_module

_SCRIPTS_DIR = Path(__file__).resolve().parent
DEFAULT_CACHE_TTL_S = 3600.0


def compute_cache_key(
    url: str,
    *,
    mode: str = "auto",
    extra: Mapping[str, Any] | None = None,
) -> str:
    payload = {"url": str(url or "").strip(), "mode": str(mode or "auto").strip().lower()}
    if extra:
        payload["extra"] = dict(extra)
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def read_cache(
    cache_dir: Path | str | None,
    key: str,
    *,
    ttl_s: float = DEFAULT_CACHE_TTL_S,
) -> dict[str, Any] | None:
    if not cache_dir or not key:
        return None
    path = Path(cache_dir) / f"{key}.json"
    if not path.is_file():
        return None
    try:
        if ttl_s >= 0 and (time.time() - path.stat().st_mtime) > ttl_s:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def write_cache(
    cache_dir: Path | str | None,
    key: str,
    value: Mapping[str, Any],
) -> None:
    if not cache_dir or not key:
        return
    try:
        root = Path(cache_dir)
        root.mkdir(parents=True, exist_ok=True)
        (root / f"{key}.json").write_text(
            json.dumps(dict(value), ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )
    except Exception:
        return

# Legacy ghost_hands.cdp_channel and ghost_hands.pool_scheduler were consolidated
# into the 8-module core (browser_farm / orchestrator / seat_runtime).
CDPChannelManager: Any = None
OwnedBrowser: Any = None
TargetAllowlist: Any = None
WebSocketCDPTransport: Any = None
find_chromium_executable: Any = None
PoolScheduler: Any = None
from fractalpus.research.bitemporal_pyramid import (  # noqa: E402
    DEFAULT_PYRAMID_PATH,
    refresh_pyramid,
)

# R6 dynamic concurrency / timeout / size bounds (zero invented hard caps)
DEFAULT_MAX_TABS: int | None = None
HARD_CAP_TABS: int | None = None
MAX_CONCURRENCY_PER_HOST: int = 2
MIN_HOST_INTERVAL_MS = 500
DEFAULT_PER_TAB_TIMEOUT_S = 15.0
DEFAULT_FARM_WALL_CLOCK_S = 120.0
WS_MAX_SIZE_BYTES = 16 * 1024 * 1024

# Hyper-parallel SOTA research engine bounds & constants
HYPER_PARALLEL_DEFAULT_SOURCES: int | None = None
HYPER_PARALLEL_HARD_CAP: int | None = None
DEFAULT_MAX_PER_DOMAIN: int = 3
DEFAULT_RAM_HEADROOM_FRACTION: float = 0.15
DEFAULT_RAM_HEADROOM_FLOOR_MB: float = 2048.0
DEFAULT_BROWSER_SOURCE_RAM_MB: float = 180.0
DEFAULT_LIGHTWEIGHT_SOURCE_RAM_MB: float = 32.0
_BROWSER_MODES = frozenset({"live", "cdp_live", "ghost_hands", "web_swarm"})
UNTRUSTED_WEB_CONTENT_START = "[UNTRUSTED_WEB_CONTENT]"
UNTRUSTED_WEB_CONTENT_END = "[/UNTRUSTED_WEB_CONTENT]"
STATUS_OK = "OK"
STATUS_BLOCKED = "BLOCKED"
STATUS_HUMAN_HANDOFF_REQUIRED = "HUMAN_HANDOFF_REQUIRED"
STATUS_TIMEOUT = "TIMEOUT"
STATUS_ERROR = "ERROR"

MAX_BLOCK_CHARS = 2000
MAX_PAGE_CHARS = 32000
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
_UNTRUSTED_START_RE = re.compile(r"\[UNTRUSTED_WEB_CONTENT\]", re.IGNORECASE)
_UNTRUSTED_END_RE = re.compile(r"\[/UNTRUSTED_WEB_CONTENT\]", re.IGNORECASE)
_DEFAULT_USER_AGENT = "FractalpusScout/3.0"
_LAB_BLOG_HOSTS = frozenset(
    {
        "openai.com",
        "www.openai.com",
        "deepmind.google",
        "deepmind.com",
        "www.deepmind.com",
        "research.google",
        "ai.meta.com",
        "blog.google",
        "blogs.microsoft.com",
        "blogs.nvidia.com",
        "engineering.fb.com",
        "bair.berkeley.edu",
        "lilianweng.github.io",
        "colah.github.io",
        "distill.pub",
        "mistral.ai",
        "cohere.com",
        "stability.ai",
        "x.ai",
    }
)
_DOCS_HOSTS_SUFFIXES = (".readthedocs.io", ".readthedocs.org")
_VALID_HYPER_MODES = frozenset({"mock", "http", "live", "ghost_hands", "auto"})

_CAPSULE_JS = """(() => {
  const MAX_BLOCK_CHARS = 2000;
  const MAX_PAGE_CHARS = 32000;
  const ZW_RE = /[\\u200b\\u200c\\u200d\\u2060\\ufeff]/g;
  const FORBIDDEN_SELECTOR = 'script,style,noscript,template';
  const cleanText = (el, maxLen, collapseWs) => {
    if (!el) return '';
    const clone = el.cloneNode(true);
    clone.querySelectorAll(FORBIDDEN_SELECTOR).forEach(node => node.remove());
    let text = (clone.textContent || '').replace(ZW_RE, '');
    if (collapseWs) text = text.replace(/\\s+/g, ' ');
    text = text.trim();
    return text.length > maxLen ? text.slice(0, maxLen) : text;
  };
  let usedChars = 0;
  const takeBudget = (str) => {
    if (!str) return '';
    const remaining = MAX_PAGE_CHARS - usedChars;
    if (remaining <= 0) return '';
    const out = str.length > remaining ? str.slice(0, remaining) : str;
    usedChars += out.length;
    return out;
  };
  const isInsideForbidden = (el) => Boolean(el && el.closest && el.closest(FORBIDDEN_SELECTOR));
  const title = takeBudget((document.title || '').replace(ZW_RE, '').trim().slice(0, MAX_BLOCK_CHARS));
  const headings = [];
  for (const el of Array.from(document.querySelectorAll('h1,h2,h3'))) {
    if (headings.length >= 40 || usedChars >= MAX_PAGE_CHARS) break;
    if (isInsideForbidden(el)) continue;
    const t = takeBudget(cleanText(el, MAX_BLOCK_CHARS, true));
    if (t) headings.push(t);
  }
  const text_blocks = [];
  for (const el of Array.from(document.querySelectorAll('p,li,article'))) {
    if (text_blocks.length >= 60 || usedChars >= MAX_PAGE_CHARS) break;
    if (isInsideForbidden(el)) continue;
    const t = takeBudget(cleanText(el, MAX_BLOCK_CHARS, true));
    if (t) text_blocks.push(t);
  }
  const code_blocks = [];
  for (const el of Array.from(document.querySelectorAll('pre,code'))) {
    if (code_blocks.length >= 30 || usedChars >= MAX_PAGE_CHARS) break;
    if (isInsideForbidden(el)) continue;
    const t = takeBudget(cleanText(el, MAX_BLOCK_CHARS, false));
    if (t) code_blocks.push(t);
  }
  const links = [];
  for (const el of Array.from(document.querySelectorAll('a[href]'))) {
    if (links.length >= 50) break;
    if (isInsideForbidden(el)) continue;
    const href = (el.getAttribute('href') || '').replace(ZW_RE, '').trim();
    if (!href) continue;
    links.push({ text: cleanText(el, 120, true), href });
  }
  const final_url = (location && location.href) ? String(location.href) : '';
  return {
    title,
    final_url,
    headings,
    text_blocks,
    code_blocks,
    links,
    console_errors: Array.isArray(window.__culConsoleErrors)
      ? window.__culConsoleErrors.slice(0, 20).map(e => String(e).replace(ZW_RE, '').slice(0, MAX_BLOCK_CHARS))
      : []
  };
})()"""

_DOM_READY_JS = (
    "(() => ({ readyState: document.readyState || '', href: (location && location.href) || '' }))()"
)


class _InlineUrlGuard:
    """Minimal self-contained SSRF/access-block guard (replaces legacy cul_url_guard)."""

    BLOCKED_SSRF = "BLOCKED_SSRF"
    BLOCKED_ROBOTS = "BLOCKED_ROBOTS"
    BLOCKED_BY_CAPTCHA = "BLOCKED_BY_CAPTCHA"
    AUTH_REQUIRED = "AUTH_REQUIRED"

    class UrlCheckResult:
        def __init__(
            self,
            *,
            allowed: bool,
            url: str,
            normalized_url: str,
            reason: str | None = None,
            detail: str = "",
            resolved_ips: tuple[str, ...] = (),
        ) -> None:
            self.allowed = allowed
            self.url = url
            self.normalized_url = normalized_url
            self.reason = reason
            self.detail = detail
            self.resolved_ips = resolved_ips

    class AccessBlockResult:
        def __init__(self, *, blocked: bool, reason: str | None = None, detail: str = "") -> None:
            self.blocked = blocked
            self.reason = reason
            self.detail = detail

    @classmethod
    def validate_url(
        cls,
        url: str,
        *,
        allow_private: bool = False,
        resolver: Callable[[str], Any] | None = None,
    ) -> _InlineUrlGuard.UrlCheckResult:
        import ipaddress
        import socket

        raw = str(url or "").strip()
        parts = urlsplit(raw)
        scheme = (parts.scheme or "").lower()
        host = (parts.hostname or "").strip().lower().rstrip(".")
        if scheme not in ("http", "https") or not host:
            return cls.UrlCheckResult(
                allowed=False, url=raw, normalized_url=raw, reason=cls.BLOCKED_SSRF, detail="invalid_url"
            )
        if not allow_private and (host == "localhost" or host.endswith((".localhost", ".local"))):
            return cls.UrlCheckResult(
                allowed=False, url=raw, normalized_url=raw, reason=cls.BLOCKED_SSRF, detail="loopback_host"
            )
        ips: list[str] = []
        try:
            ip = ipaddress.ip_address(host)
            ips = [str(ip)]
        except ValueError:
            if resolver is not None:
                try:
                    ips = [str(x) for x in (resolver(host) or ())]
                except Exception:
                    return cls.UrlCheckResult(
                        allowed=False, url=raw, normalized_url=raw, reason=cls.BLOCKED_SSRF, detail="dns_resolution_failed"
                    )
            else:
                try:
                    ips = [info[4][0] for info in socket.getaddrinfo(host, None)]
                except Exception:
                    return cls.UrlCheckResult(
                        allowed=False, url=raw, normalized_url=raw, reason=cls.BLOCKED_SSRF, detail="dns_resolution_failed"
                    )
        if not allow_private:
            if not ips:
                return cls.UrlCheckResult(
                    allowed=False, url=raw, normalized_url=raw, reason=cls.BLOCKED_SSRF, detail="dns_resolution_failed"
                )
            for raw_ip in ips:
                try:
                    ip = ipaddress.ip_address(raw_ip)
                except ValueError:
                    return cls.UrlCheckResult(
                        allowed=False, url=raw, normalized_url=raw, reason=cls.BLOCKED_SSRF, detail="invalid_ip"
                    )
                if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
                    return cls.UrlCheckResult(
                        allowed=False, url=raw, normalized_url=raw, reason=cls.BLOCKED_SSRF, detail="non_public_ip", resolved_ips=tuple(ips)
                    )
        norm_url = f"{scheme}://{parts.netloc.lower()}{parts.path or '/'}"
        if parts.query:
            norm_url += f"?{parts.query}"
        return cls.UrlCheckResult(allowed=True, url=raw, normalized_url=norm_url, resolved_ips=tuple(ips))

    @classmethod
    def guard_url(
        cls,
        url: str,
        *,
        strict_robots: bool = True,
        allow_private: bool = False,
        user_agent: str = _DEFAULT_USER_AGENT,
        resolver: Callable[[str], Any] | None = None,
        robots_fetcher: Callable[[str], tuple[int, str]] | None = None,
    ) -> _InlineUrlGuard.UrlCheckResult:
        res = cls.validate_url(url, allow_private=allow_private, resolver=resolver)
        if not res.allowed or not strict_robots or robots_fetcher is None:
            return res
        parts = urlsplit(res.normalized_url)
        robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
        try:
            status, body = robots_fetcher(robots_url)
        except Exception:
            return cls.UrlCheckResult(
                allowed=False, url=url, normalized_url=res.normalized_url, reason=cls.BLOCKED_ROBOTS, detail="robots_fetch_failed", resolved_ips=res.resolved_ips
            )
        if status in (404, 410):
            return res
        if 200 <= status < 300:
            rp = RobotFileParser()
            rp.parse((body or "").splitlines())
            if not rp.can_fetch(user_agent, res.normalized_url):
                return cls.UrlCheckResult(
                    allowed=False, url=url, normalized_url=res.normalized_url, reason=cls.BLOCKED_ROBOTS, detail="robots_disallowed", resolved_ips=res.resolved_ips
                )
        return res

    @classmethod
    def detect_access_block(
        cls,
        *,
        http_status: int | None = None,
        url: str = "",
        title: str = "",
        text: str = "",
        html: str = "",
    ) -> _InlineUrlGuard.AccessBlockResult:
        if http_status == 401:
            return cls.AccessBlockResult(blocked=True, reason=cls.AUTH_REQUIRED, detail="http_401")
        if http_status == 403:
            sample = f"{title} {text}".lower()
            if "sign in" in sample or "log in" in sample:
                return cls.AccessBlockResult(blocked=True, reason=cls.AUTH_REQUIRED, detail="http_403_auth")
            return cls.AccessBlockResult(blocked=True, reason=cls.BLOCKED_BY_CAPTCHA, detail="http_403")
        sample = f"{title}\n{text}\n{html}".lower()
        for marker in ("cf-turnstile", "g-recaptcha", "h-captcha", "verify you are human", "just a moment..."):
            if marker in sample:
                return cls.AccessBlockResult(blocked=True, reason=cls.BLOCKED_BY_CAPTCHA, detail=marker)
        return cls.AccessBlockResult(blocked=False)


class _InlineHttpFetcher:
    """Minimal fallback static HTTP fetcher (replaces legacy cul_http_fetcher)."""

    @staticmethod
    def fetch_static_url(
        url: str,
        *,
        timeout_s: float = DEFAULT_PER_TAB_TIMEOUT_S,
        strict_robots: bool = True,
        allow_private: bool = False,
        resolver: Callable[[str], Any] | None = None,
        robots_fetcher: Callable[[str], tuple[int, str]] | None = None,
    ) -> dict[str, Any]:
        return {
            "ok": False,
            "url": url,
            "final_url": url,
            "status_code": None,
            "error": "static_http_fetcher_unavailable",
            "title": "",
            "text": "",
            "html": "",
        }


def _load_url_guard() -> Any:
    """Return the built-in SSRF/robots/access-block guard."""
    return _InlineUrlGuard


def _load_http_fetcher() -> Any:
    """Return the built-in static HTTP fetcher fallback."""
    return _InlineHttpFetcher


def _websockets_available() -> bool:
    """Return True if the optional ``websockets`` package is importable."""
    return importlib.util.find_spec("websockets") is not None


def find_browser_binary(browser_path: str = "") -> str | None:
    """Return *browser_path* if valid, else auto-detect a Chromium/Edge binary."""
    explicit = (browser_path or "").strip()
    if explicit:
        return explicit if Path(explicit).is_file() else None
    return find_chromium_executable()


def probe_host_resources() -> dict[str, Any]:
    """Return live OS free/total physical RAM (MiB) and CPU thread count (pure stdlib)."""
    cpu_count = max(1, os.cpu_count() or 1)
    platform = sys.platform
    total_ram_mb: float | None = None
    free_ram_mb: float | None = None
    probe_source = "fallback_unknown"

    try:
        if platform == "win32":
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                total_ram_mb = round(stat.ullTotalPhys / (1024.0 * 1024.0), 2)
                free_ram_mb = round(stat.ullAvailPhys / (1024.0 * 1024.0), 2)
                probe_source = "win32_GlobalMemoryStatusEx"
        elif platform.startswith("linux"):
            meminfo_path = Path("/proc/meminfo")
            if meminfo_path.is_file():
                kv: dict[str, float] = {}
                for line in meminfo_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                    m = re.match(r"^([A-Za-z_]+):\s+(\d+)\s*kB", line)
                    if m:
                        kv[m.group(1)] = float(m.group(2)) / 1024.0
                if "MemTotal" in kv:
                    total_ram_mb = round(kv["MemTotal"], 2)
                if "MemAvailable" in kv:
                    free_ram_mb = round(kv["MemAvailable"], 2)
                elif "MemFree" in kv:
                    free_ram_mb = round(
                        kv["MemFree"] + kv.get("Buffers", 0.0) + kv.get("Cached", 0.0),
                        2,
                    )
                if total_ram_mb is not None or free_ram_mb is not None:
                    probe_source = "linux_proc_meminfo"
        elif platform == "darwin":
            tot_proc = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                capture_output=True,
                text=True,
                timeout=1.0,
                check=False,
            )
            if tot_proc.returncode == 0 and tot_proc.stdout.strip().isdigit():
                total_ram_mb = round(int(tot_proc.stdout.strip()) / (1024.0 * 1024.0), 2)
            vm_proc = subprocess.run(
                ["vm_stat"],
                capture_output=True,
                text=True,
                timeout=1.0,
                check=False,
            )
            if vm_proc.returncode == 0 and vm_proc.stdout:
                page_size = 4096
                m_ps = re.search(r"page size of (\d+) bytes", vm_proc.stdout)
                if m_ps:
                    page_size = int(m_ps.group(1))
                free_pages = 0
                for label in ("Pages free", "Pages inactive", "Pages speculative"):
                    m_pg = re.search(rf"^{re.escape(label)}:\s+(\d+)\.", vm_proc.stdout, re.MULTILINE)
                    if m_pg:
                        free_pages += int(m_pg.group(1))
                if free_pages > 0:
                    free_ram_mb = round((free_pages * page_size) / (1024.0 * 1024.0), 2)
            if total_ram_mb is not None or free_ram_mb is not None:
                probe_source = "darwin_sysctl_vm_stat"
    except Exception:
        total_ram_mb = None
        free_ram_mb = None
        probe_source = "fallback_unknown"

    return {
        "os": platform,
        "cpu_count": cpu_count,
        "total_ram_mb": total_ram_mb,
        "free_ram_mb": free_ram_mb,
        "probe_source": probe_source,
    }


def _safe_call_resource_probe(
    resource_probe: Callable[[], Mapping[str, Any]] | None,
) -> dict[str, Any]:
    probe_fn = resource_probe or probe_host_resources
    cpu_fallback = max(1, os.cpu_count() or 1)
    try:
        raw = probe_fn()
        if not isinstance(raw, Mapping):
            raise TypeError(f"Expected mapping from resource_probe, got {type(raw).__name__}")
        cpu_raw = raw.get("cpu_count")
        cpu_count = max(1, int(cpu_raw)) if cpu_raw is not None else cpu_fallback
        tot_raw = raw.get("total_ram_mb")
        total_ram_mb = float(tot_raw) if tot_raw is not None else None
        free_raw = raw.get("free_ram_mb")
        free_ram_mb = float(free_raw) if free_raw is not None else None
        probe_source = str(raw.get("probe_source") or "fallback_unknown")
        os_name = str(raw.get("os") or sys.platform)
        return {
            "os": os_name,
            "cpu_count": cpu_count,
            "total_ram_mb": total_ram_mb,
            "free_ram_mb": free_ram_mb,
            "probe_source": probe_source,
        }
    except Exception:
        return {
            "os": sys.platform,
            "cpu_count": cpu_fallback,
            "total_ram_mb": None,
            "free_ram_mb": None,
            "probe_source": "fallback_unknown",
        }


def resolve_effective_concurrency(
    requested: int | None,
    *,
    source_count: int | None = None,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
    mode: str = "auto",
    ram_headroom_fraction: float = DEFAULT_RAM_HEADROOM_FRACTION,
    ram_headroom_floor_mb: float = DEFAULT_RAM_HEADROOM_FLOOR_MB,
    per_source_ram_mb: float | None = None,
) -> dict[str, Any]:
    """Resolve effective concurrency using live OS RAM/CPU headroom with zero static caps."""
    probe = _safe_call_resource_probe(resource_probe)
    cpu_count = probe["cpu_count"]
    total_ram_mb = probe["total_ram_mb"]
    free_ram_mb = probe["free_ram_mb"]
    probe_source = probe["probe_source"]

    if per_source_ram_mb is not None and per_source_ram_mb > 0:
        per_src_mb = float(per_source_ram_mb)
    elif mode in _BROWSER_MODES:
        per_src_mb = DEFAULT_BROWSER_SOURCE_RAM_MB
    else:
        per_src_mb = DEFAULT_LIGHTWEIGHT_SOURCE_RAM_MB

    headroom_mb: float | None = None
    ram_budget: int | None = None
    if free_ram_mb is not None:
        ref_total = total_ram_mb if (total_ram_mb is not None and total_ram_mb > 0) else free_ram_mb
        abs_floor = min(ram_headroom_floor_mb, ref_total * 0.5)
        headroom_mb = max(abs_floor, ref_total * ram_headroom_fraction)
        usable_mb = max(0.0, free_ram_mb - headroom_mb)
        ram_budget = max(1, int(usable_mb // per_src_mb))

    if requested is not None:
        effective_concurrency = max(1, int(requested))
        admission_mode = "explicit_verbatim"
    elif ram_budget is not None:
        admission_mode = "live_ram_adaptive"
        if source_count is not None and source_count > 0:
            effective_concurrency = max(1, min(ram_budget, int(source_count)))
        else:
            effective_concurrency = ram_budget
    else:
        admission_mode = "cpu_adaptive"
        cpu_budget = max(1, cpu_count * 4)
        if source_count is not None and source_count > 0:
            effective_concurrency = max(1, min(cpu_budget, int(source_count)))
        else:
            effective_concurrency = cpu_budget

    return {
        "requested_concurrency": None if requested is None else max(1, int(requested)),
        "effective_concurrency": effective_concurrency,
        "admission_mode": admission_mode,
        "host_free_ram_mb": free_ram_mb,
        "host_total_ram_mb": total_ram_mb,
        "host_cpu_count": cpu_count,
        "ram_headroom_mb": headroom_mb,
        "ram_budget_concurrency": ram_budget,
        "source_count": source_count,
        "per_source_ram_mb": per_src_mb,
        "probe_source": probe_source,
        "pressure_throttled": False,
        "pressure_events": 0,
    }


def _clamp_max_concurrency(value: int | None) -> int:
    if value is not None:
        return max(1, int(value))
    return int(resolve_effective_concurrency(None)["effective_concurrency"])


def _escape_untrusted_fence_tags(value: str) -> str:
    escaped = _UNTRUSTED_START_RE.sub("[UNTRUSTED_WEB_CONTENT_ESCAPED]", value)
    return _UNTRUSTED_END_RE.sub("[/UNTRUSTED_WEB_CONTENT_ESCAPED]", escaped)


def fence_untrusted_web_content(text: str, *, url: str = "", title: str = "") -> str:
    """Wrap untrusted web text inside explicit delimiters, escaping nested tags."""
    lines: list[str] = [UNTRUSTED_WEB_CONTENT_START]
    safe_url = _escape_untrusted_fence_tags(_strip_zero_width(str(url or ""))).strip()
    safe_title = _escape_untrusted_fence_tags(_strip_zero_width(str(title or ""))).strip()
    safe_body = _escape_untrusted_fence_tags(_strip_zero_width(str(text or "")))
    if safe_url:
        lines.append(f"URL: {safe_url}")
    if safe_title:
        lines.append(f"Title: {safe_title}")
    if safe_body:
        lines.append(safe_body)
    lines.append(UNTRUSTED_WEB_CONTENT_END)
    return "\n".join(lines)


def classify_source_kind(url: str) -> str:
    """Classify a URL into ``arxiv``, ``github``, ``lab_blog``, ``docs``, or ``web``."""
    parts = urlsplit((url or "").strip())
    host = (parts.hostname or parts.netloc or "").lower().rstrip(".")
    path = (parts.path or "").lower()

    if host == "arxiv.org" or host.endswith(".arxiv.org"):
        return "arxiv"
    if host in {"github.com", "raw.githubusercontent.com", "gist.github.com"} or host.endswith(
        ".github.com"
    ):
        return "github"
    if (
        host.startswith(("docs.", "developer.", "devdocs."))
        or host.endswith(_DOCS_HOSTS_SUFFIXES)
        or path == "/docs"
        or "/docs/" in path
        or "/documentation" in path
        or "/api-reference" in path
        or "/reference/" in path
    ):
        return "docs"
    if (
        host in _LAB_BLOG_HOSTS
        or host.startswith(("blog.", "blogs.", "research."))
        or path == "/blog"
        or "/blog/" in path
        or "/blogs/" in path
        or "/research/" in path
        or "/posts/" in path
        or (host == "huggingface.co" and path.startswith("/blog"))
    ):
        return "lab_blog"
    return "web"


def try_load_web_swarm_orchestrator() -> tuple[Any | None, str | None]:
    """Dynamically import ``fractalpus.ghost_hands.web_swarm`` if available.

    Returns ``(module, None)`` when ``WebSwarmOrchestrator``, ``TabTaskSpec``,
    and ``TabActionStep`` are all exposed, else ``(None, reason_str)``.
    """
    try:
        mod = importlib.import_module("fractalpus.ghost_hands.web_swarm")
    except Exception as exc:
        return None, f"web_swarm_import_unavailable: {type(exc).__name__}: {exc}"
    required = ("WebSwarmOrchestrator", "TabTaskSpec", "TabActionStep")
    missing = [name for name in required if not hasattr(mod, name)]
    if missing:
        return None, f"web_swarm_missing_symbols: {', '.join(missing)}"
    return mod, None


def _strip_zero_width(text: str) -> str:
    return _ZERO_WIDTH_RE.sub("", text)


def _extract_origin(url: str) -> str:
    """Return ``about:blank`` for ``about:blank``, else ``scheme://netloc``."""
    raw = (url or "").strip()
    if raw.lower() == "about:blank":
        return "about:blank"
    parts = urlsplit(raw)
    if parts.scheme and parts.netloc:
        return f"{parts.scheme.lower()}://{parts.netloc.lower()}"
    return raw


def _extract_host(url: str) -> str:
    parts = urlsplit((url or "").strip())
    return (parts.hostname or parts.netloc or "").lower()


def _empty_capsule(
    url: str,
    *,
    error: str | None = None,
    elapsed_ms: float = 0.0,
    block_reason: str | None = None,
    final_url: str | None = None,
) -> dict[str, Any]:
    return {
        "url": url,
        "final_url": url if final_url is None else str(final_url),
        "title": "",
        "headings": [],
        "text_blocks": [],
        "code_blocks": [],
        "links": [],
        "console_errors": [],
        "elapsed_ms": elapsed_ms,
        "error": error,
        "block_reason": block_reason,
    }


def _normalize_capsule(
    url: str,
    raw: dict[str, Any] | None,
    *,
    elapsed_ms: float = 0.0,
    error: str | None = None,
    block_reason: str | None = None,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return _empty_capsule(
            url,
            error=error,
            elapsed_ms=elapsed_ms,
            block_reason=block_reason,
        )

    used_chars = 0

    def _cap_text(value: Any, *, max_len: int = MAX_BLOCK_CHARS) -> str:
        nonlocal used_chars
        cleaned = _strip_zero_width(str(value))
        if len(cleaned) > max_len:
            cleaned = cleaned[:max_len]
        remaining = MAX_PAGE_CHARS - used_chars
        if remaining <= 0:
            return ""
        if len(cleaned) > remaining:
            cleaned = cleaned[:remaining]
        used_chars += len(cleaned)
        return cleaned

    title = _cap_text(raw.get("title", ""))
    headings = [t for h in (raw.get("headings") or [])[:40] if (t := _cap_text(h))]
    text_blocks = [t for tb in (raw.get("text_blocks") or [])[:60] if (t := _cap_text(tb))]
    code_blocks = [t for cb in (raw.get("code_blocks") or [])[:30] if (t := _cap_text(cb))]
    links: list[dict[str, str]] = []
    for item in (raw.get("links") or [])[:50]:
        if isinstance(item, dict):
            href = _strip_zero_width(str(item.get("href", ""))).strip()
            text = _strip_zero_width(str(item.get("text", "")))[:120]
            if href:
                links.append({"text": text, "href": href})
        elif isinstance(item, str):
            href = _strip_zero_width(item).strip()
            if href:
                links.append({"text": "", "href": href})
    console_errors = [
        _strip_zero_width(str(e))[:MAX_BLOCK_CHARS]
        for e in (raw.get("console_errors") or [])[:20]
    ]
    final_url = _strip_zero_width(str(raw.get("final_url") or url)).strip() or url

    return {
        "url": url,
        "final_url": final_url,
        "title": title,
        "headings": headings,
        "text_blocks": text_blocks,
        "code_blocks": code_blocks,
        "links": links,
        "console_errors": console_errors,
        "elapsed_ms": elapsed_ms,
        "error": error,
        "block_reason": block_reason,
    }


def _default_mock_resolver(_hostname: str) -> list[str]:
    """Synthetic public-IP resolver for offline mock mode.

    IP literals and ``localhost``/``.local`` are rejected by ``_InlineUrlGuard``
    before this resolver is consulted.
    """
    return ["93.184.216.34"]


def _default_mock_robots_fetcher(_robots_url: str) -> tuple[int, str]:
    """Synthetic allow-all robots fetcher for offline mock mode."""
    return 200, "User-agent: *\nAllow: /\n"


def _evaluate_robots_with_fetcher(
    normalized_url: str,
    *,
    strict_robots: bool,
    robots_fetcher: Callable[[str], tuple[int, str]],
    user_agent: str = _DEFAULT_USER_AGENT,
) -> tuple[bool, str | None, str]:
    guard = _load_url_guard()
    parts = urlsplit(normalized_url)
    origin = f"{parts.scheme.lower()}://{parts.netloc.lower()}"
    robots_url = f"{origin}/robots.txt"
    try:
        status, body = robots_fetcher(robots_url)
    except Exception:
        if strict_robots:
            return False, guard.BLOCKED_ROBOTS, "robots_fetch_failed"
        return True, None, "robots_fetch_failed_ignored"

    if status in (404, 410):
        return True, None, "robots_allow_all"
    if 200 <= status < 300:
        rp = RobotFileParser()
        rp.parse((body or "").splitlines())
        if rp.can_fetch(user_agent, normalized_url):
            return True, None, ""
        return False, guard.BLOCKED_ROBOTS, "robots_disallowed"
    if strict_robots:
        return False, guard.BLOCKED_ROBOTS, "robots_fetch_failed"
    return True, None, "robots_fetch_failed_ignored"


def _guard_target_url(
    url: str,
    *,
    is_mock: bool,
    strict_robots: bool,
    allow_private: bool,
    resolver: Callable[[str], Any] | None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None,
) -> Any:
    """Validate a target URL fail-closed via ``_InlineUrlGuard``."""
    guard = _load_url_guard()
    eff_resolver = resolver if resolver is not None else (_default_mock_resolver if is_mock else None)
    eff_robots = (
        robots_fetcher
        if robots_fetcher is not None
        else (_default_mock_robots_fetcher if is_mock else None)
    )

    if eff_resolver is None:
        return guard.guard_url(
            url,
            strict_robots=strict_robots,
            allow_private=allow_private,
            user_agent=_DEFAULT_USER_AGENT,
            resolver=None,
            robots_fetcher=eff_robots,
        )

    ssrf_res = guard.validate_url(url, allow_private=allow_private, resolver=eff_resolver)
    if not ssrf_res.allowed:
        return ssrf_res

    if strict_robots and eff_robots is not None:
        allowed, reason, detail = _evaluate_robots_with_fetcher(
            ssrf_res.normalized_url,
            strict_robots=strict_robots,
            robots_fetcher=eff_robots,
            user_agent=_DEFAULT_USER_AGENT,
        )
        if not allowed:
            return guard.UrlCheckResult(
                allowed=False,
                url=url,
                normalized_url=ssrf_res.normalized_url,
                reason=reason,
                detail=detail,
                resolved_ips=ssrf_res.resolved_ips,
            )
    elif strict_robots:
        return guard.guard_url(
            url,
            strict_robots=strict_robots,
            allow_private=allow_private,
            user_agent=_DEFAULT_USER_AGENT,
            resolver=eff_resolver,
            robots_fetcher=None,
        )
    return ssrf_res


def _apply_access_block_check(
    capsule: dict[str, Any],
    *,
    http_status: int | None = None,
) -> dict[str, Any]:
    """Run fail-closed CAPTCHA/auth detection on an extracted capsule."""
    guard = _load_url_guard()
    blk = guard.detect_access_block(
        http_status=http_status,
        url=str(capsule.get("final_url") or capsule.get("url") or ""),
        title=str(capsule.get("title") or ""),
        text=" ".join(capsule.get("text_blocks") or []),
    )
    if blk.blocked:
        return _empty_capsule(
            str(capsule.get("url") or ""),
            error=f"{blk.reason}: {blk.detail}",
            elapsed_ms=float(capsule.get("elapsed_ms") or 0.0),
            block_reason=blk.reason,
            final_url=str(capsule.get("final_url") or capsule.get("url") or ""),
        )
    return capsule


def _stub_fixture_for_url(url: str) -> dict[str, Any]:
    parts = urlsplit(url)
    host = parts.netloc or url
    path = parts.path or "/"
    return {
        "title": f"Stub: {host}{path}",
        "final_url": url,
        "headings": [f"Heading for {host}", f"Section {path}"],
        "text_blocks": [f"Deterministic mock summary for {url}."],
        "code_blocks": [f"# example for {host}"],
        "links": [{"text": host, "href": url}],
        "console_errors": [],
    }


class MockScoutCDPTransport:
    """Deterministic in-memory CDP transport for browser-free research scouting."""

    def __init__(
        self,
        fixtures: dict[str, dict[str, Any]] | None = None,
        failing_urls: dict[str, str] | set[str] | None = None,
        delay_s: float = 0.0,
    ) -> None:
        self._fixtures: dict[str, dict[str, Any]] = dict(fixtures) if fixtures else {}
        if isinstance(failing_urls, dict):
            self._failing_urls: dict[str, str] = {k: str(v) for k, v in failing_urls.items()}
        elif failing_urls:
            self._failing_urls = {u: f"Simulated failure for {u}" for u in failing_urls}
        else:
            self._failing_urls = {}
        self.delay_s = float(delay_s)
        self.in_flight = 0
        self.max_in_flight = 0
        self.host_in_flight: dict[str, int] = {}
        self.host_max_in_flight: dict[str, int] = {}
        self.total_sent = 0
        self._session_urls: dict[str, str] = {}

    def bind_session(self, session_id: str, url: str) -> None:
        """Associate a mock CDP ``session_id`` with a target URL."""
        self._session_urls[session_id] = url

    async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        method = payload.get("method", "")
        params = payload.get("params") or {}
        session_id = str(payload.get("sessionId", ""))
        url = self._session_urls.get(session_id, str(params.get("url", "")))
        host = _extract_host(url)
        is_tab_cmd = method != "Target.closeTarget"

        self.total_sent += 1
        if is_tab_cmd:
            self.in_flight += 1
            if self.in_flight > self.max_in_flight:
                self.max_in_flight = self.in_flight
            if host:
                cur = self.host_in_flight.get(host, 0) + 1
                self.host_in_flight[host] = cur
                if cur > self.host_max_in_flight.get(host, 0):
                    self.host_max_in_flight[host] = cur
        try:
            if self.delay_s > 0:
                await asyncio.sleep(self.delay_s)

            if method == "Page.navigate":
                nav_url = str(params.get("url", url))
                if session_id:
                    self._session_urls[session_id] = nav_url
                if nav_url in self._failing_urls:
                    raise RuntimeError(self._failing_urls[nav_url])
                return {
                    "id": payload["id"],
                    "sessionId": session_id,
                    "result": {"frameId": f"frame-{session_id}", "url": nav_url},
                }

            if url in self._failing_urls:
                raise RuntimeError(self._failing_urls[url])

            if method == "Runtime.enable":
                return {
                    "id": payload["id"],
                    "sessionId": session_id,
                    "result": {},
                }

            if method == "Runtime.evaluate":
                fixture = self._fixtures.get(url) or _stub_fixture_for_url(url)
                return {
                    "id": payload["id"],
                    "sessionId": session_id,
                    "result": {"result": {"type": "object", "value": fixture}},
                }

            return {
                "id": payload["id"],
                "sessionId": session_id,
                "result": {"ok": True, "method": method},
            }
        finally:
            if is_tab_cmd:
                self.in_flight -= 1
                if host:
                    self.host_in_flight[host] = max(0, self.host_in_flight.get(host, 1) - 1)


def parse_retry_after_seconds(value: Any) -> float | None:
    """Parse an HTTP ``Retry-After`` header value (seconds or RFC 7231 HTTP-date)."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0.0, float(value))
    text = str(value).strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, float(delta))
    except Exception:
        return None


class _AsyncNoopContext:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False


class _HostRateLimiter:
    """Enforces per-host concurrency politeness, spacing, and HTTP 429 Retry-After."""

    def __init__(
        self,
        *,
        max_per_host: int | None = DEFAULT_MAX_PER_DOMAIN,
        min_interval_ms: float = MIN_HOST_INTERVAL_MS,
    ) -> None:
        self._max_per_host: int | None = (
            max(1, int(max_per_host)) if max_per_host is not None else None
        )
        self._min_interval_s = max(0.0, float(min_interval_ms) / 1000.0)
        self._sems: dict[str, asyncio.Semaphore] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_start: dict[str, float] = {}
        self._retry_after_until: dict[str, float] = {}
        self.rate_limit_events: dict[str, int] = {}

    def semaphore(self, host: str) -> Any:
        if self._max_per_host is None:
            return _AsyncNoopContext()
        sem = self._sems.get(host)
        if sem is None:
            sem = asyncio.Semaphore(self._max_per_host)
            self._sems[host] = sem
        return sem

    def record_rate_limit(
        self,
        host: str,
        retry_after_s: float | None = None,
        *,
        default_backoff_s: float = 1.0,
    ) -> None:
        if not host:
            return
        self.rate_limit_events[host] = self.rate_limit_events.get(host, 0) + 1
        wait_s = max(0.0, float(retry_after_s)) if retry_after_s is not None else max(0.0, float(default_backoff_s))
        until = time.monotonic() + wait_s
        prev = self._retry_after_until.get(host, 0.0)
        if until > prev:
            self._retry_after_until[host] = until

    async def wait_turn(self, host: str) -> None:
        if not host:
            return
        if self._min_interval_s <= 0.0 and host not in self._retry_after_until:
            return
        lock = self._locks.get(host)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[host] = lock
        async with lock:
            now = time.monotonic()
            retry_until = self._retry_after_until.get(host)
            if retry_until is not None and retry_until > now:
                await asyncio.sleep(retry_until - now)
                now = time.monotonic()
            if self._min_interval_s > 0.0:
                last = self._last_start.get(host)
                if last is not None:
                    delay = self._min_interval_s - (now - last)
                    if delay > 0.0:
                        await asyncio.sleep(delay)
            self._last_start[host] = time.monotonic()


class _DynamicMemoryAdmissionController:
    """Live RAM pressure backpressure gate that never deadlocks or clamps up front."""

    def __init__(
        self,
        *,
        resource_probe: Callable[[], Mapping[str, Any]] | None = None,
        headroom_mb: float | None = None,
        probe_min_interval_s: float = 0.25,
        max_wait_cycles: int = 8,
        backoff_s: float = 0.02,
    ) -> None:
        self._custom_probe = resource_probe is not None
        self._resource_probe = resource_probe
        self._headroom_mb = headroom_mb
        self._probe_min_interval_s = max(0.0, float(probe_min_interval_s))
        self._max_wait_cycles = max(1, int(max_wait_cycles))
        self._backoff_s = max(0.001, float(backoff_s))
        self._cond = asyncio.Condition()
        self._in_flight = 0
        self._last_probe_ts = 0.0
        self._last_free_ram_mb: float | None = None
        self.pressure_throttled = False
        self.pressure_events = 0
        self.min_observed_free_ram_mb: float | None = None

    def _sample_free_ram_mb(self) -> float | None:
        now = time.monotonic()
        if not self._custom_probe and (now - self._last_probe_ts) < self._probe_min_interval_s:
            return self._last_free_ram_mb
        probe = _safe_call_resource_probe(self._resource_probe)
        self._last_probe_ts = now
        free_mb = probe["free_ram_mb"]
        self._last_free_ram_mb = free_mb
        if free_mb is not None:
            if self.min_observed_free_ram_mb is None or free_mb < self.min_observed_free_ram_mb:
                self.min_observed_free_ram_mb = free_mb
        return free_mb

    async def acquire(self) -> None:
        async with self._cond:
            for _ in range(self._max_wait_cycles):
                if self._in_flight < 1 or self._headroom_mb is None:
                    break
                free_mb = self._sample_free_ram_mb()
                if free_mb is None or free_mb >= self._headroom_mb:
                    break
                self.pressure_throttled = True
                self.pressure_events += 1
                try:
                    await asyncio.wait_for(self._cond.wait(), timeout=self._backoff_s)
                except asyncio.TimeoutError:
                    pass
            self._in_flight += 1

    async def release(self) -> None:
        async with self._cond:
            self._in_flight = max(0, self._in_flight - 1)
            self._cond.notify()


def load_urls(
    urls: list[str] | None = None,
    urls_file: str | Path | None = None,
) -> list[str]:
    """Load and normalize target URLs from CLI args and/or a JSON file."""
    collected: list[str] = []
    if urls:
        for entry in urls:
            for part in str(entry).split(","):
                cleaned = part.strip()
                if cleaned:
                    collected.append(cleaned)

    if urls_file is not None and str(urls_file).strip():
        path = Path(urls_file)
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict) and isinstance(data.get("urls"), list):
            items = data["urls"]
        else:
            raise ValueError(
                f"Invalid URLs JSON format in {path}: expected list of strings or {{'urls': [...]}}"
            )
        for item in items:
            if not isinstance(item, str):
                raise ValueError(
                    f"Invalid URL entry in {path}: expected string, got {type(item).__name__}"
                )
            cleaned = item.strip()
            if cleaned:
                collected.append(cleaned)

    if not collected:
        raise ValueError("No valid URLs provided via --urls or --urls-file")
    return collected


async def _wait_for_dom_ready(
    mgr: CDPChannelManager,
    session_id: str,
    url: str,
    *,
    timeout_s: float,
    poll_interval_s: float = 0.05,
) -> bool:
    """Poll document.readyState until the navigated page finishes loading."""
    target_is_blank = (url or "").strip().lower() == "about:blank"
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        res = await asyncio.wait_for(
            mgr.send_command(
                session_id,
                "Runtime.evaluate",
                {"expression": _DOM_READY_JS, "returnByValue": True},
                timeout=max(0.1, remaining),
            ),
            timeout=max(0.1, remaining),
        )
        val = (
            res.get("result", {}).get("result", {}).get("value")
            if isinstance(res, dict)
            else None
        )
        if isinstance(val, dict):
            ready_state = str(val.get("readyState", ""))
            href = str(val.get("href", "")).strip().lower()
            navigated = target_is_blank or (href != "" and href != "about:blank")
            if navigated and ready_state == "complete":
                return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(min(poll_interval_s, max(0.0, deadline - time.monotonic())))


async def _scout_single_tab(
    mgr: CDPChannelManager,
    session_id: str,
    url: str,
    *,
    timeout_s: float,
    is_mock: bool,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        await asyncio.wait_for(
            mgr.send_command(session_id, "Runtime.enable", {}, timeout=timeout_s),
            timeout=timeout_s,
        )
        await asyncio.wait_for(
            mgr.send_command(session_id, "Page.navigate", {"url": url}, timeout=timeout_s),
            timeout=timeout_s,
        )
        if not is_mock:
            await _wait_for_dom_ready(mgr, session_id, url, timeout_s=timeout_s)
        eval_res = await asyncio.wait_for(
            mgr.send_command(
                session_id,
                "Runtime.evaluate",
                {"expression": _CAPSULE_JS, "returnByValue": True},
                timeout=timeout_s,
            ),
            timeout=timeout_s,
        )
        raw_val = (
            eval_res.get("result", {}).get("result", {}).get("value")
            if isinstance(eval_res, dict)
            else None
        )
        elapsed_ms = 0.0 if is_mock else round((time.perf_counter() - t0) * 1000.0, 2)
        capsule = _normalize_capsule(
            url,
            raw_val if isinstance(raw_val, dict) else None,
            elapsed_ms=elapsed_ms,
        )
        http_status = raw_val.get("http_status") if isinstance(raw_val, dict) else None
        status_int = http_status if isinstance(http_status, int) and not isinstance(http_status, bool) else None
        return _apply_access_block_check(capsule, http_status=status_int)
    except Exception as exc:
        elapsed_ms = 0.0 if is_mock else round((time.perf_counter() - t0) * 1000.0, 2)
        return _empty_capsule(url, error=str(exc), elapsed_ms=elapsed_ms)


def _create_ws_transport(ws_url: str, *, timeout_s: float) -> WebSocketCDPTransport:
    kwargs: dict[str, Any] = {
        "connect_timeout": timeout_s,
        "command_timeout": timeout_s,
    }
    sig = inspect.signature(WebSocketCDPTransport.__init__)
    if "max_size" in sig.parameters:
        kwargs["max_size"] = WS_MAX_SIZE_BYTES
    return WebSocketCDPTransport(ws_url, **kwargs)


async def _gather_with_wall_clock(
    urls: list[str],
    coros: list[Any],
    *,
    farm_wall_clock_s: float,
) -> list[dict[str, Any]]:
    tasks = [asyncio.create_task(c) for c in coros]
    try:
        return list(await asyncio.wait_for(asyncio.gather(*tasks), timeout=farm_wall_clock_s))
    except asyncio.TimeoutError:
        for task in tasks:
            if not task.done():
                task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        capsules: list[dict[str, Any]] = []
        for url, res in zip(urls, results):
            if isinstance(res, dict):
                capsules.append(res)
            elif isinstance(res, asyncio.CancelledError):
                capsules.append(
                    _empty_capsule(url, error=f"Farm wall-clock timeout ({farm_wall_clock_s}s)")
                )
            else:
                capsules.append(_empty_capsule(url, error=str(res)))
        return capsules


def _preflight_urls(
    urls: list[str],
    *,
    is_mock: bool,
    strict_robots: bool,
    allow_private: bool,
    resolver: Callable[[str], Any] | None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None,
) -> tuple[list[tuple[int, str]], list[dict[str, Any] | None]]:
    """Run ``_InlineUrlGuard`` on every URL before opening any tab or browser."""
    allowed_entries: list[tuple[int, str]] = []
    slots: list[dict[str, Any] | None] = [None] * len(urls)
    for idx, url in enumerate(urls):
        check = _guard_target_url(
            url,
            is_mock=is_mock,
            strict_robots=strict_robots,
            allow_private=allow_private,
            resolver=resolver,
            robots_fetcher=robots_fetcher,
        )
        if not check.allowed:
            reason = check.reason or "BLOCKED_SSRF"
            detail = check.detail or "blocked"
            slots[idx] = _empty_capsule(
                url,
                error=f"{reason}: {detail}",
                elapsed_ms=0.0,
                block_reason=reason,
                final_url=url,
            )
        else:
            allowed_entries.append((idx, url))
    return allowed_entries, slots


async def _scout_urls_mock(
    urls: list[str],
    *,
    timeout_s: float = DEFAULT_PER_TAB_TIMEOUT_S,
    max_concurrency: int | None = DEFAULT_MAX_TABS,
    max_per_host: int | None = MAX_CONCURRENCY_PER_HOST,
    min_host_interval_ms: float = MIN_HOST_INTERVAL_MS,
    farm_wall_clock_s: float = DEFAULT_FARM_WALL_CLOCK_S,
    strict_robots: bool = True,
    allow_private: bool = False,
    resolver: Callable[[str], Any] | None = None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None = None,
    mock_transport: MockScoutCDPTransport | None = None,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
    ram_headroom_mb: float | None = None,
) -> list[dict[str, Any]]:
    allowed_entries, slots = _preflight_urls(
        urls,
        is_mock=True,
        strict_robots=strict_robots,
        allow_private=allow_private,
        resolver=resolver,
        robots_fetcher=robots_fetcher,
    )
    if not allowed_entries:
        return [s for s in slots if s is not None]

    resolved = resolve_effective_concurrency(
        max_concurrency,
        source_count=len(allowed_entries),
        resource_probe=resource_probe,
        mode="mock",
    )
    clamped_concurrency = resolved["effective_concurrency"]
    eff_headroom = ram_headroom_mb if ram_headroom_mb is not None else resolved["ram_headroom_mb"]
    admission = _DynamicMemoryAdmissionController(
        resource_probe=resource_probe,
        headroom_mb=eff_headroom,
    )
    transport = mock_transport if mock_transport is not None else MockScoutCDPTransport()
    origins = tuple(dict.fromkeys(_extract_origin(u) for _, u in allowed_entries))
    allowlist = TargetAllowlist(allowed_origins=origins)
    mgr = CDPChannelManager(transport, allowlist)
    global_sem = asyncio.Semaphore(clamped_concurrency)
    host_limiter = _HostRateLimiter(
        max_per_host=max_per_host,
        min_interval_ms=min_host_interval_ms,
    )

    async def _run_one(idx: int, url: str) -> dict[str, Any]:
        host = _extract_host(url)
        async with global_sem:
            async with host_limiter.semaphore(host):
                await admission.acquire()
                try:
                    await host_limiter.wait_turn(host)
                    tid = f"mock-target-{idx}"
                    sid = f"mock-session-{idx}"
                    origin = _extract_origin(url)
                    transport.bind_session(sid, url)
                    mgr.register_tab(tid, sid, origin, url=url)
                    try:
                        return await _scout_single_tab(
                            mgr,
                            sid,
                            url,
                            timeout_s=timeout_s,
                            is_mock=True,
                        )
                    finally:
                        mgr.unregister_tab(sid)
                finally:
                    await admission.release()

    allowed_urls = [u for _, u in allowed_entries]
    results = await _gather_with_wall_clock(
        allowed_urls,
        [_run_one(idx, url) for idx, url in allowed_entries],
        farm_wall_clock_s=farm_wall_clock_s,
    )
    for (idx, _url), capsule in zip(allowed_entries, results):
        slots[idx] = capsule
    return [s for s in slots if s is not None]


async def _scout_urls_live(
    urls: list[str],
    *,
    browser_path: str,
    timeout_s: float = DEFAULT_PER_TAB_TIMEOUT_S,
    max_concurrency: int | None = DEFAULT_MAX_TABS,
    max_per_host: int | None = MAX_CONCURRENCY_PER_HOST,
    min_host_interval_ms: float = MIN_HOST_INTERVAL_MS,
    farm_wall_clock_s: float = DEFAULT_FARM_WALL_CLOCK_S,
    strict_robots: bool = True,
    allow_private: bool = False,
    resolver: Callable[[str], Any] | None = None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None = None,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
    ram_headroom_mb: float | None = None,
) -> list[dict[str, Any]]:
    allowed_entries, slots = _preflight_urls(
        urls,
        is_mock=False,
        strict_robots=strict_robots,
        allow_private=allow_private,
        resolver=resolver,
        robots_fetcher=robots_fetcher,
    )
    if not allowed_entries:
        # Fail-closed: never launch a browser if every URL was blocked.
        return [s for s in slots if s is not None]

    resolved = resolve_effective_concurrency(
        max_concurrency,
        source_count=len(allowed_entries),
        resource_probe=resource_probe,
        mode="live",
    )
    clamped_concurrency = resolved["effective_concurrency"]
    eff_headroom = ram_headroom_mb if ram_headroom_mb is not None else resolved["ram_headroom_mb"]
    admission = _DynamicMemoryAdmissionController(
        resource_probe=resource_probe,
        headroom_mb=eff_headroom,
    )
    scheduler = PoolScheduler(":memory:")
    try:
        with OwnedBrowser(browser_path, headless=True, startup_timeout=timeout_s) as browser:
            transport = _create_ws_transport(browser.browser_ws_url, timeout_s=timeout_s)
            await transport.connect()
            try:
                origins = tuple(dict.fromkeys(_extract_origin(u) for _, u in allowed_entries))
                allowlist = TargetAllowlist(allowed_origins=origins)
                mgr = CDPChannelManager(transport, allowlist)
                global_sem = asyncio.Semaphore(clamped_concurrency)
                host_limiter = _HostRateLimiter(
                    max_per_host=max_per_host,
                    min_interval_ms=min_host_interval_ms,
                )
                cmd_id_counter = 1_000_000
                cmd_id_lock = asyncio.Lock()

                async def _send_browser(method: str, params: dict[str, Any]) -> dict[str, Any]:
                    nonlocal cmd_id_counter
                    async with cmd_id_lock:
                        cmd_id_counter += 1
                        cmd_id = cmd_id_counter
                    return await asyncio.wait_for(
                        transport.send({"id": cmd_id, "method": method, "params": params}),
                        timeout=timeout_s,
                    )

                async def _run_one(url: str) -> dict[str, Any]:
                    host = _extract_host(url)
                    origin = _extract_origin(url)
                    async with global_sem:
                        async with host_limiter.semaphore(host):
                            await admission.acquire()
                            try:
                                await host_limiter.wait_turn(host)
                                t0 = time.perf_counter()
                                target_id: str | None = None
                                session_id: str | None = None
                                lease = None
                                try:
                                    lease = scheduler.acquire_lease(
                                        worker_id=f"scout-{host}",
                                        app_origin=origin,
                                        tier=1,
                                        ttl_sec=max(30.0, timeout_s * 2.0),
                                    )
                                    created = await _send_browser(
                                        "Target.createTarget",
                                        {"url": "about:blank"},
                                    )
                                    target_id = created["result"]["targetId"]
                                    attached = await _send_browser(
                                        "Target.attachToTarget",
                                        {"targetId": target_id, "flatten": True},
                                    )
                                    session_id = attached["result"]["sessionId"]
                                    mgr.register_tab(target_id, session_id, origin, url=url)
                                    capsule = await _scout_single_tab(
                                        mgr,
                                        session_id,
                                        url,
                                        timeout_s=timeout_s,
                                        is_mock=False,
                                    )
                                    if capsule.get("error"):
                                        scheduler.record_failure(origin)
                                    else:
                                        scheduler.record_success(origin)
                                    return capsule
                                except Exception as exc:
                                    scheduler.record_failure(origin)
                                    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                                    return _empty_capsule(url, error=str(exc), elapsed_ms=elapsed_ms)
                                finally:
                                    if session_id is not None:
                                        mgr.unregister_tab(session_id)
                                    if target_id is not None:
                                        try:
                                            await _send_browser(
                                                "Target.closeTarget",
                                                {"targetId": target_id},
                                            )
                                        except Exception:
                                            pass
                                    if lease is not None:
                                        try:
                                            scheduler.release_lease(lease.lease_id)
                                        except Exception:
                                            pass
                            finally:
                                await admission.release()

                allowed_urls = [u for _, u in allowed_entries]
                results = await _gather_with_wall_clock(
                    allowed_urls,
                    [_run_one(url) for _, url in allowed_entries],
                    farm_wall_clock_s=farm_wall_clock_s,
                )
                for (idx, _url), capsule in zip(allowed_entries, results):
                    slots[idx] = capsule
            finally:
                await transport.close()
    finally:
        scheduler.close()

    return [s for s in slots if s is not None]


def _compute_capsule_content_sha256(capsule: Mapping[str, Any]) -> str:
    existing = str(capsule.get("content_sha256") or "").strip().lower()
    if len(existing) == 64 and all(ch in "0123456789abcdef" for ch in existing):
        return existing
    parts = [
        str(capsule.get("title") or ""),
        *(str(h) for h in (capsule.get("headings") or [])),
        *(str(t) for t in (capsule.get("text_blocks") or [])),
        *(str(c) for c in (capsule.get("code_blocks") or [])),
    ]
    joined = _strip_zero_width("\n".join(parts))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def _is_timeout_error(error: str | None) -> bool:
    if not error:
        return False
    lowered = error.lower()
    return "timeout" in lowered or "timed out" in lowered


def _enrich_hyper_capsule(
    capsule: dict[str, Any],
    *,
    raw_content_sha256: str = "",
) -> dict[str, Any]:
    out = dict(capsule)
    url = str(out.get("url") or "")
    final_url = str(out.get("final_url") or url)
    block_reason = out.get("block_reason")
    error = out.get("error")
    handoff: dict[str, Any] | None = None

    existing_handoff = out.get("handoff") if isinstance(out.get("handoff"), Mapping) else None
    if block_reason in ("BLOCKED_BY_CAPTCHA", "AUTH_REQUIRED") or (
        existing_handoff is not None and bool(existing_handoff.get("required"))
    ):
        status = STATUS_HUMAN_HANDOFF_REQUIRED
        out["text_blocks"] = []
        out["code_blocks"] = []
        eff_reason = str(
            block_reason
            or (existing_handoff.get("reason") if existing_handoff is not None else "")
            or STATUS_HUMAN_HANDOFF_REQUIRED
        )
        handoff = dict(existing_handoff) if existing_handoff is not None else {}
        handoff.setdefault("required", True)
        handoff.setdefault("status", STATUS_HUMAN_HANDOFF_REQUIRED)
        handoff.setdefault("reason", eff_reason)
    elif block_reason in ("BLOCKED_SSRF", "BLOCKED_ROBOTS", "BLOCKED", "BLOCKED_ORIGIN"):
        status = STATUS_BLOCKED
    elif error:
        status = STATUS_TIMEOUT if _is_timeout_error(str(error)) else STATUS_ERROR
    else:
        status = STATUS_OK

    if raw_content_sha256 and not out.get("content_sha256"):
        out["content_sha256"] = raw_content_sha256

    body_lines: list[str] = []
    if status == STATUS_OK:
        body_lines.extend(str(h) for h in (out.get("headings") or []))
        body_lines.extend(str(t) for t in (out.get("text_blocks") or []))
        body_lines.extend(str(c) for c in (out.get("code_blocks") or []))

    out["status"] = status
    out["source_kind"] = classify_source_kind(final_url or url)
    out["untrusted_content"] = True
    out["fenced_content"] = fence_untrusted_web_content(
        "\n".join(body_lines),
        url=final_url or url,
        title=str(out.get("title") or "") if status == STATUS_OK else "",
    )
    out["content_sha256"] = _compute_capsule_content_sha256(out)
    out["handoff"] = handoff
    return out


def _build_callable_kwargs(fn: Callable[..., Any], candidates: Mapping[str, Any]) -> dict[str, Any]:
    """Filter keyword arguments to those accepted by *fn*."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    params = sig.parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(candidates)
    return {
        name: value
        for name, value in candidates.items()
        if name in params
        and params[name].kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }


async def _invoke_http_fetcher(
    fetcher: Callable[..., Any] | None,
    url: str,
    *,
    timeout_s: float,
    strict_robots: bool,
    allow_private: bool,
    resolver: Callable[[str], Any] | None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None,
) -> Mapping[str, Any]:
    if fetcher is None:
        http_mod = _load_http_fetcher()
        return await asyncio.to_thread(
            http_mod.fetch_static_url,
            url,
            timeout_s=timeout_s,
            strict_robots=strict_robots,
            allow_private=allow_private,
            resolver=resolver,
            robots_fetcher=robots_fetcher,
        )
    candidates = {
        "timeout_s": timeout_s,
        "strict_robots": strict_robots,
        "allow_private": allow_private,
        "resolver": resolver,
        "robots_fetcher": robots_fetcher,
    }
    kwargs = _build_callable_kwargs(fetcher, candidates)
    if inspect.iscoroutinefunction(fetcher):
        return await fetcher(url, **kwargs)
    res = await asyncio.to_thread(fetcher, url, **kwargs)
    if inspect.isawaitable(res):
        return await res
    return res


def _normalize_http_result_to_capsule(url: str, raw: Mapping[str, Any] | Any, *, elapsed_ms: float) -> tuple[dict[str, Any], str]:
    if not isinstance(raw, Mapping):
        return _empty_capsule(url, error=f"invalid_http_fetcher_result: {type(raw).__name__}", elapsed_ms=elapsed_ms), ""
    raw_sha = str(raw.get("content_sha256") or "")
    error_val = raw.get("error")
    block_reason_val = raw.get("block_reason")
    error = str(error_val) if error_val else None
    block_reason = str(block_reason_val) if block_reason_val else None
    final_url = str(raw.get("final_url") or url)
    http_status = raw.get("http_status")
    status_int = (
        http_status
        if isinstance(http_status, int) and not isinstance(http_status, bool)
        else None
    )

    capsule_in: dict[str, Any] = {
        "title": raw.get("title", ""),
        "final_url": final_url,
        "headings": raw.get("headings") or [],
        "text_blocks": raw.get("text_blocks") or (
            [str(raw.get("text"))] if raw.get("text") else []
        ),
        "code_blocks": raw.get("code_blocks") or [],
        "links": raw.get("links") or [],
        "console_errors": raw.get("console_errors") or [],
    }
    capsule = _normalize_capsule(
        url,
        capsule_in,
        elapsed_ms=elapsed_ms,
        error=error,
        block_reason=block_reason,
    )
    if block_reason is None and error is None:
        capsule = _apply_access_block_check(capsule, http_status=status_int)
    elif block_reason in ("BLOCKED_BY_CAPTCHA", "AUTH_REQUIRED"):
        capsule = _empty_capsule(
            url,
            error=error or block_reason,
            elapsed_ms=elapsed_ms,
            block_reason=block_reason,
            final_url=final_url,
        )
    return capsule, raw_sha


def _build_web_swarm_tasks(
    allowed_entries: list[tuple[int, str]],
    *,
    web_swarm_mod: Any | None,
    timeout_s: float,
) -> list[Any]:
    tasks: list[Any] = []
    spec_cls = getattr(web_swarm_mod, "TabTaskSpec", None) if web_swarm_mod is not None else None
    step_cls = getattr(web_swarm_mod, "TabActionStep", None) if web_swarm_mod is not None else None

    for idx, url in allowed_entries:
        task_id = f"scout-{idx}"
        origin = _extract_origin(url)
        source_kind = classify_source_kind(url)
        steps: list[Any]
        if step_cls is not None:
            try:
                step_kwargs = _build_callable_kwargs(
                    step_cls,
                    {"action": "extract", "params": {"format": "markdown"}},
                )
                steps = [step_cls(**step_kwargs)] if step_kwargs else [
                    {"action": "extract", "params": {"format": "markdown"}}
                ]
            except Exception:
                steps = [{"action": "extract", "params": {"format": "markdown"}}]
        else:
            steps = [{"action": "extract", "params": {"format": "markdown"}}]

        if spec_cls is not None:
            spec_candidates = {
                "tab_id": task_id,
                "task_id": task_id,
                "url": url,
                "origin": origin,
                "source_kind": source_kind,
                "steps": tuple(steps),
                "deadline_s": timeout_s,
                "timeout_s": timeout_s,
                "timeout": timeout_s,
                "extract_format": "markdown",
            }
            spec_kwargs = _build_callable_kwargs(spec_cls, spec_candidates)
            try:
                tasks.append(spec_cls(**spec_kwargs))
                continue
            except Exception:
                pass
        tasks.append(
            {
                "tab_id": task_id,
                "task_id": task_id,
                "url": url,
                "origin": origin,
                "source_kind": source_kind,
                "steps": steps,
                "deadline_s": timeout_s,
                "timeout_s": timeout_s,
            }
        )
    return tasks


def _map_swarm_handoff_reason(handoff: Mapping[str, Any] | None, error: str | None) -> str:
    tokens: list[str] = []
    if isinstance(handoff, Mapping):
        tokens.append(str(handoff.get("category") or ""))
        tokens.append(str(handoff.get("reason") or ""))
    if error:
        tokens.append(str(error))
    haystack = " ".join(tokens).lower()
    if any(k in haystack for k in ("login", "signin", "sign-in", "auth", "mfa", "2fa", "otp", "payment", "password")):
        return "AUTH_REQUIRED"
    return "BLOCKED_BY_CAPTCHA"


def _extract_swarm_item_capsule(url: str, item: Any) -> tuple[dict[str, Any], str]:
    if isinstance(item, Mapping):
        raw = item
    elif hasattr(item, "__dict__"):
        raw = dict(vars(item))
    else:
        return _empty_capsule(url, error=f"invalid_web_swarm_result: {type(item).__name__}"), ""

    # Unwrap nested capsule / result dicts if present
    nested = raw.get("capsule") or raw.get("result") or raw.get("data")
    merged: dict[str, Any] = dict(nested) if isinstance(nested, Mapping) else dict(raw)
    for k in (
        "url",
        "final_url",
        "error",
        "block_reason",
        "elapsed_ms",
        "elapsed_s",
        "http_status",
        "content_sha256",
        "status",
        "handoff",
        "extracted_text",
    ):
        if k not in merged and k in raw and raw[k] is not None:
            merged[k] = raw[k]
    merged.setdefault("url", url)

    if not merged.get("text_blocks") and not merged.get("text") and merged.get("extracted_text"):
        merged["text"] = str(merged["extracted_text"])

    elapsed_ms_val = merged.get("elapsed_ms")
    if elapsed_ms_val is not None:
        try:
            elapsed_ms = max(0.0, float(elapsed_ms_val))
        except (TypeError, ValueError):
            elapsed_ms = 0.0
    elif merged.get("elapsed_s") is not None:
        try:
            elapsed_ms = max(0.0, float(merged["elapsed_s"]) * 1000.0)
        except (TypeError, ValueError):
            elapsed_ms = 0.0
    else:
        elapsed_ms = 0.0

    item_status = str(merged.get("status") or "").strip().upper()
    raw_handoff = merged.get("handoff") if isinstance(merged.get("handoff"), Mapping) else None
    if item_status == STATUS_HUMAN_HANDOFF_REQUIRED or (
        raw_handoff is not None and bool(raw_handoff.get("required"))
    ):
        reason = merged.get("block_reason") or _map_swarm_handoff_reason(
            raw_handoff,
            str(merged["error"]) if merged.get("error") else None,
        )
        cap = _empty_capsule(
            url,
            error=str(merged.get("error") or reason),
            elapsed_ms=elapsed_ms,
            block_reason=str(reason),
            final_url=str(merged.get("final_url") or url),
        )
        cap["handoff"] = dict(raw_handoff) if raw_handoff is not None else {
            "required": True,
            "status": STATUS_HUMAN_HANDOFF_REQUIRED,
            "reason": str(reason),
        }
        return cap, str(merged.get("content_sha256") or "")

    if item_status == STATUS_BLOCKED and not merged.get("block_reason"):
        err_text = str(merged.get("error") or "").lower()
        if any(k in err_text for k in ("ssrf", "private", "loopback", "metadata", "169.254", "127.0.0.1", "localhost", "scheme")):
            merged["block_reason"] = "BLOCKED_SSRF"
        elif "robot" in err_text:
            merged["block_reason"] = "BLOCKED_ROBOTS"
        else:
            merged["block_reason"] = "BLOCKED"

    return _normalize_http_result_to_capsule(url, merged, elapsed_ms=elapsed_ms)


async def _run_web_swarm_bridge(
    allowed_entries: list[tuple[int, str]],
    *,
    orchestrator: Any | None,
    web_swarm_mod: Any | None,
    max_concurrency: int,
    max_per_domain: int | None,
    timeout_s: float,
    farm_wall_clock_s: float,
) -> tuple[dict[int, dict[str, Any]], dict[int, float], int, dict[str, int]]:
    active_orch = orchestrator
    if active_orch is None:
        if web_swarm_mod is None:
            raise RuntimeError("web_swarm module unavailable")
        orch_cls = web_swarm_mod.WebSwarmOrchestrator
        init_kwargs = _build_callable_kwargs(
            orch_cls.__init__,
            {
                "max_concurrency": max_concurrency,
                "max_tabs": max_concurrency,
                "max_per_domain": max_per_domain,
                "max_per_host": max_per_domain,
                "timeout_s": timeout_s,
                "per_tab_timeout_s": timeout_s,
            },
        )
        active_orch = orch_cls(**init_kwargs)

    tasks = _build_web_swarm_tasks(
        allowed_entries,
        web_swarm_mod=web_swarm_mod,
        timeout_s=timeout_s,
    )

    method = None
    if callable(active_orch) and not hasattr(active_orch, "run_batch"):
        method = active_orch
    else:
        for name in (
            "run_batch",
            "execute_batch",
            "run_tasks_async",
            "run_tasks",
            "execute_tasks",
            "run_swarm",
            "scout_urls",
            "run",
            "execute",
        ):
            cand = getattr(active_orch, name, None)
            if callable(cand):
                method = cand
                break
    if method is None:
        raise RuntimeError("web_swarm orchestrator exposes no supported batch execution method")

    call_kwargs = _build_callable_kwargs(
        method,
        {
            "max_concurrency": max_concurrency,
            "max_per_domain": max_per_domain,
            "timeout_s": timeout_s,
            "farm_wall_clock_s": farm_wall_clock_s,
        },
    )
    t0 = time.perf_counter()
    if inspect.iscoroutinefunction(method):
        raw_results = await asyncio.wait_for(
            method(tasks, **call_kwargs),
            timeout=farm_wall_clock_s,
        )
    else:
        raw_res = await asyncio.wait_for(
            asyncio.to_thread(method, tasks, **call_kwargs),
            timeout=farm_wall_clock_s,
        )
        if inspect.isawaitable(raw_res):
            raw_results = await asyncio.wait_for(raw_res, timeout=farm_wall_clock_s)
        else:
            raw_results = raw_res
    batch_elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    by_url_or_id: dict[str, Any] = {}
    ordered_items: list[Any] = []
    if isinstance(raw_results, Mapping):
        if isinstance(raw_results.get("results"), (list, tuple)):
            ordered_items = list(raw_results["results"])
        elif isinstance(raw_results.get("capsules"), (list, tuple)):
            ordered_items = list(raw_results["capsules"])
        else:
            by_url_or_id = {str(k): v for k, v in raw_results.items()}
    elif isinstance(raw_results, (list, tuple)):
        ordered_items = list(raw_results)
    elif isinstance(getattr(raw_results, "results", None), (list, tuple)):
        ordered_items = list(getattr(raw_results, "results"))
    elif isinstance(getattr(raw_results, "capsules", None), (list, tuple)):
        ordered_items = list(getattr(raw_results, "capsules"))
    else:
        raise RuntimeError(f"Unsupported web_swarm result type: {type(raw_results).__name__}")

    for item in ordered_items:
        if isinstance(item, Mapping):
            key_url = item.get("url")
            key_id = item.get("task_id") or item.get("tab_id")
            if key_url:
                by_url_or_id[str(key_url)] = item
            if key_id:
                by_url_or_id[str(key_id)] = item
        else:
            item_url = getattr(item, "url", None)
            item_id = getattr(item, "task_id", None) or getattr(item, "tab_id", None)
            if item_url:
                by_url_or_id[str(item_url)] = item
            if item_id:
                by_url_or_id[str(item_id)] = item

    out_capsules: dict[int, dict[str, Any]] = {}
    out_elapsed: dict[int, float] = {}
    domain_counts: dict[str, int] = {}
    per_item_fallback_ms = (
        round(batch_elapsed_ms / len(allowed_entries), 2) if allowed_entries else 0.0
    )
    for pos, (idx, url) in enumerate(allowed_entries):
        host = _extract_host(url)
        if host:
            domain_counts[host] = domain_counts.get(host, 0) + 1
        item = by_url_or_id.get(url)
        if item is None:
            item = by_url_or_id.get(f"scout-{idx}")
        if item is None and pos < len(ordered_items):
            item = ordered_items[pos]
        if item is None:
            cap = _empty_capsule(url, error="web_swarm_missing_result", elapsed_ms=per_item_fallback_ms)
            raw_sha = ""
        else:
            cap, raw_sha = _extract_swarm_item_capsule(url, item)
            if not cap.get("elapsed_ms"):
                cap["elapsed_ms"] = per_item_fallback_ms
        enriched = _enrich_hyper_capsule(cap, raw_content_sha256=raw_sha)
        out_capsules[idx] = enriched
        out_elapsed[idx] = float(enriched.get("elapsed_ms") or 0.0)

    orch_max = getattr(active_orch, "max_in_flight", None)
    if isinstance(orch_max, int) and orch_max >= 0:
        max_in_flight = orch_max
    else:
        max_in_flight = min(len(allowed_entries), max_concurrency)
    per_domain_peak = {
        host: (min(count, max_per_domain) if max_per_domain is not None else count)
        for host, count in domain_counts.items()
    }
    return out_capsules, out_elapsed, max_in_flight, per_domain_peak


async def _run_hyper_parallel_async(
    urls: list[str],
    *,
    bridge_used: str,
    effective_concurrency: int,
    effective_max_per_domain: int | None,
    min_host_interval_ms: float,
    timeout_s: float,
    farm_wall_clock_s: float,
    strict_robots: bool,
    allow_private: bool,
    resolver: Callable[[str], Any] | None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None,
    mock_transport: MockScoutCDPTransport | None,
    http_fetcher: Callable[..., Mapping[str, Any]] | None,
    web_swarm_orchestrator: Any | None,
    web_swarm_mod: Any | None,
    browser_path: str,
    preflight_is_mock: bool,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
    ram_headroom_mb: float | None = None,
) -> tuple[
    list[dict[str, Any]],
    int,
    dict[str, int],
    float,
    list[float],
    str,
    str | None,
    dict[str, Any],
]:
    allowed_entries, raw_slots = _preflight_urls(
        urls,
        is_mock=preflight_is_mock,
        strict_robots=strict_robots,
        allow_private=allow_private,
        resolver=resolver,
        robots_fetcher=robots_fetcher,
    )
    slots: list[dict[str, Any] | None] = [
        _enrich_hyper_capsule(s) if s is not None else None for s in raw_slots
    ]
    empty_runtime = {
        "pressure_throttled": False,
        "pressure_events": 0,
        "min_observed_free_ram_mb": None,
        "domain_rate_limit_events": {},
    }
    if not allowed_entries:
        final = [s for s in slots if s is not None]
        return final, 0, {}, 0.0, [0.0] * len(final), bridge_used, None, empty_runtime

    t_parallel_start = time.perf_counter()
    active_bridge = bridge_used
    fallback_reason: str | None = None
    max_in_flight = 0
    domain_in_flight: dict[str, int] = {}
    per_domain_peak: dict[str, int] = {}
    per_url_ms: list[float] = [0.0] * len(urls)

    if active_bridge == "web_swarm":
        try:
            sw_caps, sw_elapsed, sw_peak, sw_dom_peak = await _run_web_swarm_bridge(
                allowed_entries,
                orchestrator=web_swarm_orchestrator,
                web_swarm_mod=web_swarm_mod,
                max_concurrency=effective_concurrency,
                max_per_domain=effective_max_per_domain,
                timeout_s=timeout_s,
                farm_wall_clock_s=farm_wall_clock_s,
            )
            for idx, cap in sw_caps.items():
                slots[idx] = cap
                per_url_ms[idx] = sw_elapsed.get(idx, 0.0)
            parallel_elapsed_ms = round((time.perf_counter() - t_parallel_start) * 1000.0, 2)
            return (
                [s for s in slots if s is not None],
                sw_peak,
                sw_dom_peak,
                parallel_elapsed_ms,
                per_url_ms,
                "web_swarm",
                None,
                empty_runtime,
            )
        except Exception as exc:
            fallback_reason = f"web_swarm_error: {type(exc).__name__}: {exc}"
            active_bridge = "mock_cdp" if mock_transport is not None else "static_http"

    in_flight = 0
    global_sem = asyncio.Semaphore(effective_concurrency)
    host_limiter = _HostRateLimiter(
        max_per_host=effective_max_per_domain,
        min_interval_ms=min_host_interval_ms,
    )
    admission = _DynamicMemoryAdmissionController(
        resource_probe=resource_probe,
        headroom_mb=ram_headroom_mb,
    )

    if active_bridge == "mock_cdp":
        transport = mock_transport if mock_transport is not None else MockScoutCDPTransport()
        origins = tuple(dict.fromkeys(_extract_origin(u) for _, u in allowed_entries))
        allowlist = TargetAllowlist(allowed_origins=origins)
        mgr = CDPChannelManager(transport, allowlist)

        async def _run_mock_one(idx: int, url: str) -> tuple[int, dict[str, Any]]:
            nonlocal in_flight, max_in_flight
            host = _extract_host(url)
            # Politeness invariant: acquire per-domain semaphore BEFORE global semaphore.
            async with host_limiter.semaphore(host):
                async with global_sem:
                    await admission.acquire()
                    try:
                        await host_limiter.wait_turn(host)
                        in_flight += 1
                        if in_flight > max_in_flight:
                            max_in_flight = in_flight
                        cur_dom = domain_in_flight.get(host, 0) + 1
                        domain_in_flight[host] = cur_dom
                        if cur_dom > per_domain_peak.get(host, 0):
                            per_domain_peak[host] = cur_dom
                        t0 = time.perf_counter()
                        tid = f"hyper-target-{idx}"
                        sid = f"hyper-session-{idx}"
                        origin = _extract_origin(url)
                        transport.bind_session(sid, url)
                        mgr.register_tab(tid, sid, origin, url=url)
                        try:
                            cap = await _scout_single_tab(
                                mgr,
                                sid,
                                url,
                                timeout_s=timeout_s,
                                is_mock=True,
                            )
                        except asyncio.TimeoutError:
                            cap = _empty_capsule(url, error=f"timeout after {timeout_s}s")
                        except Exception as exc:
                            cap = _empty_capsule(url, error=str(exc))
                        finally:
                            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                            mgr.unregister_tab(sid)
                            in_flight = max(0, in_flight - 1)
                            domain_in_flight[host] = max(0, domain_in_flight.get(host, 1) - 1)
                        cap["elapsed_ms"] = elapsed_ms
                        return idx, _enrich_hyper_capsule(cap)
                    finally:
                        await admission.release()

        tasks = [asyncio.create_task(_run_mock_one(idx, url)) for idx, url in allowed_entries]
        try:
            results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=farm_wall_clock_s)
        except asyncio.TimeoutError:
            for t in tasks:
                if not t.done():
                    t.cancel()
            raw_res = await asyncio.gather(*tasks, return_exceptions=True)
            for (idx, url), res in zip(allowed_entries, raw_res):
                if isinstance(res, tuple):
                    _, cap = res
                elif isinstance(res, asyncio.CancelledError):
                    cap = _enrich_hyper_capsule(
                        _empty_capsule(url, error=f"Farm wall-clock timeout ({farm_wall_clock_s}s)")
                    )
                else:
                    cap = _enrich_hyper_capsule(_empty_capsule(url, error=str(res)))
                slots[idx] = cap
                per_url_ms[idx] = float(cap.get("elapsed_ms") or 0.0)
        else:
            for idx, cap in results:
                slots[idx] = cap
                per_url_ms[idx] = float(cap.get("elapsed_ms") or 0.0)

    elif active_bridge == "cdp_live":
        scheduler = PoolScheduler(":memory:")
        try:
            with OwnedBrowser(browser_path, headless=True, startup_timeout=timeout_s) as browser:
                ws_transport = _create_ws_transport(browser.browser_ws_url, timeout_s=timeout_s)
                await ws_transport.connect()
                try:
                    origins = tuple(dict.fromkeys(_extract_origin(u) for _, u in allowed_entries))
                    allowlist = TargetAllowlist(allowed_origins=origins)
                    mgr = CDPChannelManager(ws_transport, allowlist)
                    cmd_id_counter = 2_000_000
                    cmd_id_lock = asyncio.Lock()

                    async def _send_browser(method: str, params: dict[str, Any]) -> dict[str, Any]:
                        nonlocal cmd_id_counter
                        async with cmd_id_lock:
                            cmd_id_counter += 1
                            cmd_id = cmd_id_counter
                        return await asyncio.wait_for(
                            ws_transport.send({"id": cmd_id, "method": method, "params": params}),
                            timeout=timeout_s,
                        )

                    async def _run_live_one(idx: int, url: str) -> tuple[int, dict[str, Any]]:
                        nonlocal in_flight, max_in_flight
                        host = _extract_host(url)
                        origin = _extract_origin(url)
                        async with host_limiter.semaphore(host):
                            async with global_sem:
                                await host_limiter.wait_turn(host)
                                in_flight += 1
                                if in_flight > max_in_flight:
                                    max_in_flight = in_flight
                                cur_dom = domain_in_flight.get(host, 0) + 1
                                domain_in_flight[host] = cur_dom
                                if cur_dom > per_domain_peak.get(host, 0):
                                    per_domain_peak[host] = cur_dom
                                t0 = time.perf_counter()
                                target_id: str | None = None
                                session_id: str | None = None
                                lease = None
                                try:
                                    lease = scheduler.acquire_lease(
                                        worker_id=f"scout-{host}",
                                        app_origin=origin,
                                        tier=1,
                                        ttl_sec=max(30.0, timeout_s * 2.0),
                                    )
                                    created = await _send_browser(
                                        "Target.createTarget", {"url": "about:blank"}
                                    )
                                    target_id = created["result"]["targetId"]
                                    attached = await _send_browser(
                                        "Target.attachToTarget",
                                        {"targetId": target_id, "flatten": True},
                                    )
                                    session_id = attached["result"]["sessionId"]
                                    mgr.register_tab(target_id, session_id, origin, url=url)
                                    cap = await _scout_single_tab(
                                        mgr,
                                        session_id,
                                        url,
                                        timeout_s=timeout_s,
                                        is_mock=False,
                                    )
                                    if cap.get("error"):
                                        scheduler.record_failure(origin)
                                    else:
                                        scheduler.record_success(origin)
                                except Exception as exc:
                                    scheduler.record_failure(origin)
                                    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                                    cap = _empty_capsule(url, error=str(exc), elapsed_ms=elapsed_ms)
                                finally:
                                    if session_id is not None:
                                        mgr.unregister_tab(session_id)
                                    if target_id is not None:
                                        try:
                                            await _send_browser(
                                                "Target.closeTarget", {"targetId": target_id}
                                            )
                                        except Exception:
                                            pass
                                    if lease is not None:
                                        try:
                                            scheduler.release_lease(lease.lease_id)
                                        except Exception:
                                            pass
                                    in_flight = max(0, in_flight - 1)
                                    domain_in_flight[host] = max(
                                        0, domain_in_flight.get(host, 1) - 1
                                    )
                                return idx, _enrich_hyper_capsule(cap)

                    tasks = [
                        asyncio.create_task(_run_live_one(idx, url)) for idx, url in allowed_entries
                    ]
                    try:
                        results = await asyncio.wait_for(
                            asyncio.gather(*tasks), timeout=farm_wall_clock_s
                        )
                    except asyncio.TimeoutError:
                        for t in tasks:
                            if not t.done():
                                t.cancel()
                        raw_res = await asyncio.gather(*tasks, return_exceptions=True)
                        for (idx, url), res in zip(allowed_entries, raw_res):
                            if isinstance(res, tuple):
                                _, cap = res
                            elif isinstance(res, asyncio.CancelledError):
                                cap = _enrich_hyper_capsule(
                                    _empty_capsule(
                                        url, error=f"Farm wall-clock timeout ({farm_wall_clock_s}s)"
                                    )
                                )
                            else:
                                cap = _enrich_hyper_capsule(_empty_capsule(url, error=str(res)))
                            slots[idx] = cap
                            per_url_ms[idx] = float(cap.get("elapsed_ms") or 0.0)
                    else:
                        for idx, cap in results:
                            slots[idx] = cap
                            per_url_ms[idx] = float(cap.get("elapsed_ms") or 0.0)
                finally:
                    await ws_transport.close()
        finally:
            scheduler.close()

    else:
        # static_http bridge
        async def _run_http_one(idx: int, url: str) -> tuple[int, dict[str, Any]]:
            nonlocal in_flight, max_in_flight
            host = _extract_host(url)
            # Politeness invariant: acquire per-domain semaphore BEFORE global semaphore.
            async with host_limiter.semaphore(host):
                async with global_sem:
                    await admission.acquire()
                    try:
                        await host_limiter.wait_turn(host)
                        in_flight += 1
                        if in_flight > max_in_flight:
                            max_in_flight = in_flight
                        cur_dom = domain_in_flight.get(host, 0) + 1
                        domain_in_flight[host] = cur_dom
                        if cur_dom > per_domain_peak.get(host, 0):
                            per_domain_peak[host] = cur_dom
                        t0 = time.perf_counter()
                        raw_sha = ""
                        try:
                            raw = await asyncio.wait_for(
                                _invoke_http_fetcher(
                                    http_fetcher,
                                    url,
                                    timeout_s=timeout_s,
                                    strict_robots=strict_robots,
                                    allow_private=allow_private,
                                    resolver=resolver,
                                    robots_fetcher=robots_fetcher,
                                ),
                                timeout=timeout_s,
                            )
                            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                            if isinstance(raw, Mapping) and raw.get("http_status") == 429:
                                retry_raw = raw.get("retry_after")
                                if retry_raw is None and isinstance(raw.get("headers"), Mapping):
                                    hdrs = raw["headers"]
                                    retry_raw = hdrs.get("Retry-After") or hdrs.get("retry-after")
                                host_limiter.record_rate_limit(
                                    host, parse_retry_after_seconds(retry_raw)
                                )
                            cap, raw_sha = _normalize_http_result_to_capsule(
                                url, raw, elapsed_ms=elapsed_ms
                            )
                        except asyncio.TimeoutError:
                            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                            cap = _empty_capsule(
                                url, error=f"timeout after {timeout_s}s", elapsed_ms=elapsed_ms
                            )
                        except Exception as exc:
                            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                            cap = _empty_capsule(url, error=str(exc), elapsed_ms=elapsed_ms)
                        finally:
                            in_flight = max(0, in_flight - 1)
                            domain_in_flight[host] = max(0, domain_in_flight.get(host, 1) - 1)
                        return idx, _enrich_hyper_capsule(cap, raw_content_sha256=raw_sha)
                    finally:
                        await admission.release()

        tasks = [asyncio.create_task(_run_http_one(idx, url)) for idx, url in allowed_entries]
        try:
            results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=farm_wall_clock_s)
        except asyncio.TimeoutError:
            for t in tasks:
                if not t.done():
                    t.cancel()
            raw_res = await asyncio.gather(*tasks, return_exceptions=True)
            for (idx, url), res in zip(allowed_entries, raw_res):
                if isinstance(res, tuple):
                    _, cap = res
                elif isinstance(res, asyncio.CancelledError):
                    cap = _enrich_hyper_capsule(
                        _empty_capsule(url, error=f"Farm wall-clock timeout ({farm_wall_clock_s}s)")
                    )
                else:
                    cap = _enrich_hyper_capsule(_empty_capsule(url, error=str(res)))
                slots[idx] = cap
                per_url_ms[idx] = float(cap.get("elapsed_ms") or 0.0)
        else:
            for idx, cap in results:
                slots[idx] = cap
                per_url_ms[idx] = float(cap.get("elapsed_ms") or 0.0)

    parallel_elapsed_ms = round((time.perf_counter() - t_parallel_start) * 1000.0, 2)
    runtime_metrics = {
        "pressure_throttled": admission.pressure_throttled,
        "pressure_events": admission.pressure_events,
        "min_observed_free_ram_mb": admission.min_observed_free_ram_mb,
        "domain_rate_limit_events": dict(host_limiter.rate_limit_events),
    }
    return (
        [s for s in slots if s is not None],
        max_in_flight,
        per_domain_peak,
        parallel_elapsed_ms,
        per_url_ms,
        active_bridge,
        fallback_reason,
        runtime_metrics,
    )


def scout_sources_hyper_parallel(
    urls: Sequence[str],
    *,
    query: str = "",
    mode: str = "auto",
    max_concurrency: int | None = None,
    max_per_domain: int | None = DEFAULT_MAX_PER_DOMAIN,
    min_host_interval_ms: float = 0.0,
    timeout_s: float = DEFAULT_PER_TAB_TIMEOUT_S,
    farm_wall_clock_s: float = DEFAULT_FARM_WALL_CLOCK_S,
    strict_robots: bool = True,
    allow_private: bool = False,
    resolver: Callable[[str], Any] | None = None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None = None,
    mock_transport: MockScoutCDPTransport | None = None,
    http_fetcher: Callable[..., Mapping[str, Any]] | None = None,
    web_swarm_orchestrator: Any | None = None,
    browser_path: str = "",
    cache_dir: str | Path | None = None,
    cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
    no_cache: bool = False,
    measure_serial: bool = False,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Scout sources concurrently with live OS RAM/CPU admission, domain politeness, and Ghost Hands bridge."""
    del query  # Reserved for downstream query-aware scoring/routing alignment.
    url_list = [str(u) for u in urls]
    if mode not in _VALID_HYPER_MODES:
        raise ValueError(f"Unsupported mode {mode!r}; expected one of {sorted(_VALID_HYPER_MODES)}")

    requested_concurrency: int | None = (
        max(1, int(max_concurrency)) if max_concurrency is not None else None
    )
    resolved_admission = resolve_effective_concurrency(
        requested_concurrency,
        source_count=len(url_list) or None,
        resource_probe=resource_probe,
        mode=mode,
    )
    effective_concurrency = int(resolved_admission["effective_concurrency"])
    effective_max_per_domain: int | None = (
        max(1, int(max_per_domain)) if max_per_domain is not None else None
    )
    resolved_browser = find_browser_binary(browser_path)
    ws_ok = _websockets_available()

    bridge_fallback_reason: str | None = None
    web_swarm_mod: Any | None = None

    if mode == "ghost_hands" or (mode == "auto" and web_swarm_orchestrator is not None):
        web_swarm_mod, mod_reason = try_load_web_swarm_orchestrator()
        if web_swarm_orchestrator is not None:
            bridge_used = "web_swarm"
            effective_mode = "ghost_hands"
        elif web_swarm_mod is not None:
            bridge_used = "web_swarm"
            effective_mode = "ghost_hands"
        else:
            bridge_fallback_reason = mod_reason
            if mock_transport is not None:
                bridge_used = "mock_cdp"
                effective_mode = "mock"
            else:
                bridge_used = "static_http"
                effective_mode = "http"
    elif mode == "http":
        bridge_used = "static_http"
        effective_mode = "http"
    elif mode == "mock":
        bridge_used = "mock_cdp"
        effective_mode = "mock"
    elif mode == "live":
        if resolved_browser and ws_ok:
            bridge_used = "cdp_live"
            effective_mode = "live"
        else:
            missing: list[str] = []
            if not resolved_browser:
                missing.append("chromium_binary_missing")
            if not ws_ok:
                missing.append("websockets_missing")
            bridge_fallback_reason = "live_unavailable: " + ", ".join(missing)
            if mock_transport is not None:
                bridge_used = "mock_cdp"
                effective_mode = "mock"
            else:
                bridge_used = "static_http"
                effective_mode = "http"
    else:
        # mode == "auto" without explicit web_swarm_orchestrator
        if http_fetcher is not None:
            bridge_used = "static_http"
            effective_mode = "http"
        elif mock_transport is not None:
            bridge_used = "mock_cdp"
            effective_mode = "mock"
        elif resolved_browser and ws_ok:
            bridge_used = "cdp_live"
            effective_mode = "live"
        else:
            bridge_used = "static_http"
            effective_mode = "http"
            bridge_fallback_reason = "no_browser_or_transport_available"

    use_cache = (not no_cache) and (cache_dir is not None)
    cache_key: str | None = None
    if use_cache:
        cache_key = compute_cache_key(
            url_list,
            mode=effective_mode,
            browser_path=resolved_browser if bridge_used == "cdp_live" else "",
            timeout_s=float(timeout_s),
            max_concurrency=effective_concurrency,
        )
        cached = read_cache(cache_dir, cache_key, ttl_s=cache_ttl_s)
        if cached is not None:
            cached["cache_hit"] = True
            cached["cache_key"] = cache_key
            return cached

    if not url_list:
        empty_payload: dict[str, Any] = {
            "tool": "cul_research_scout",
            "engine": "hyper_parallel",
            "mode": effective_mode,
            "honesty_label": "unit_verified",
            "urls_requested": 0,
            "urls_succeeded": 0,
            "urls_failed": 0,
            "urls_blocked": 0,
            "urls_handoff_required": 0,
            "capsules": [],
            "telemetry": {
                "max_concurrency_requested": requested_concurrency,
                "max_concurrency_effective": effective_concurrency,
                "effective_concurrency": effective_concurrency,
                "admission_mode": resolved_admission["admission_mode"],
                "host_free_ram_mb": resolved_admission["host_free_ram_mb"],
                "host_total_ram_mb": resolved_admission["host_total_ram_mb"],
                "host_cpu_count": resolved_admission["host_cpu_count"],
                "ram_headroom_mb": resolved_admission["ram_headroom_mb"],
                "ram_budget_concurrency": resolved_admission["ram_budget_concurrency"],
                "pressure_throttled": False,
                "pressure_events": 0,
                "min_observed_free_ram_mb": resolved_admission["host_free_ram_mb"],
                "domain_rate_limit_events": {},
                "max_per_domain": effective_max_per_domain,
                "max_in_flight": 0,
                "per_domain_peak": {},
                "parallel_elapsed_ms": 0.0,
                "estimated_serial_ms": 0.0,
                "wall_clock_speedup_x": 1.0,
                "serial_mode": "measured" if measure_serial else "estimated_sum",
                "bridge_used": bridge_used,
                "bridge_fallback_reason": bridge_fallback_reason,
                "source_kind_counts": {},
            },
        }
        if use_cache and cache_key is not None:
            empty_payload["cache_hit"] = False
            empty_payload["cache_key"] = cache_key
            write_cache(cache_dir, cache_key, empty_payload)
        return empty_payload

    preflight_is_mock = (bridge_used == "mock_cdp") or (
        mock_transport is not None and resolver is None
    )

    (
        capsules,
        max_in_flight,
        per_domain_peak,
        parallel_elapsed_ms,
        per_url_ms,
        final_bridge,
        runtime_fallback_reason,
        runtime_metrics,
    ) = asyncio.run(
        _run_hyper_parallel_async(
            url_list,
            bridge_used=bridge_used,
            effective_concurrency=effective_concurrency,
            effective_max_per_domain=effective_max_per_domain,
            min_host_interval_ms=float(min_host_interval_ms),
            timeout_s=float(timeout_s),
            farm_wall_clock_s=float(farm_wall_clock_s),
            strict_robots=strict_robots,
            allow_private=allow_private,
            resolver=resolver,
            robots_fetcher=robots_fetcher,
            mock_transport=mock_transport,
            http_fetcher=http_fetcher,
            web_swarm_orchestrator=web_swarm_orchestrator,
            web_swarm_mod=web_swarm_mod,
            browser_path=resolved_browser or "",
            preflight_is_mock=preflight_is_mock,
            resource_probe=resource_probe,
            ram_headroom_mb=resolved_admission["ram_headroom_mb"],
        )
    )

    if runtime_fallback_reason is not None:
        bridge_fallback_reason = runtime_fallback_reason
    bridge_used = final_bridge
    if bridge_used == "mock_cdp":
        effective_mode = "mock"
    elif bridge_used == "static_http":
        effective_mode = "http"
    elif bridge_used == "cdp_live":
        effective_mode = "live"
    elif bridge_used == "web_swarm":
        effective_mode = "ghost_hands"

    if measure_serial:
        serial_res = scout_sources_hyper_parallel(
            url_list,
            mode=mode,
            max_concurrency=1,
            max_per_domain=1,
            min_host_interval_ms=min_host_interval_ms,
            timeout_s=timeout_s,
            farm_wall_clock_s=farm_wall_clock_s,
            strict_robots=strict_robots,
            allow_private=allow_private,
            resolver=resolver,
            robots_fetcher=robots_fetcher,
            mock_transport=mock_transport,
            http_fetcher=http_fetcher,
            web_swarm_orchestrator=web_swarm_orchestrator,
            browser_path=browser_path,
            no_cache=True,
            measure_serial=False,
        )
        estimated_serial_ms = float(serial_res["telemetry"]["parallel_elapsed_ms"])
        serial_mode = "measured"
    else:
        estimated_serial_ms = round(sum(per_url_ms), 2)
        serial_mode = "estimated_sum"

    wall_clock_speedup_x = round(estimated_serial_ms / max(parallel_elapsed_ms, 0.001), 2)

    urls_succeeded = sum(1 for c in capsules if c["status"] == STATUS_OK)
    urls_blocked = sum(1 for c in capsules if c["status"] == STATUS_BLOCKED)
    urls_handoff_required = sum(
        1 for c in capsules if c["status"] == STATUS_HUMAN_HANDOFF_REQUIRED
    )
    urls_failed = sum(1 for c in capsules if c["status"] in (STATUS_ERROR, STATUS_TIMEOUT))

    source_kind_counts: dict[str, int] = {}
    for c in capsules:
        kind = str(c.get("source_kind") or "web")
        source_kind_counts[kind] = source_kind_counts.get(kind, 0) + 1

    is_injected_double = (
        bridge_used == "mock_cdp"
        or (bridge_used == "static_http" and http_fetcher is not None)
        or (bridge_used == "web_swarm" and web_swarm_orchestrator is not None)
    )
    honesty_label = (
        "live_verified" if (not is_injected_double and urls_succeeded > 0) else "unit_verified"
    )

    payload: dict[str, Any] = {
        "tool": "cul_research_scout",
        "engine": "hyper_parallel",
        "mode": effective_mode,
        "honesty_label": honesty_label,
        "urls_requested": len(url_list),
        "urls_succeeded": urls_succeeded,
        "urls_failed": urls_failed,
        "urls_blocked": urls_blocked,
        "urls_handoff_required": urls_handoff_required,
        "capsules": capsules,
        "telemetry": {
            "max_concurrency_requested": requested_concurrency,
            "max_concurrency_effective": effective_concurrency,
            "effective_concurrency": effective_concurrency,
            "admission_mode": resolved_admission["admission_mode"],
            "host_free_ram_mb": resolved_admission["host_free_ram_mb"],
            "host_total_ram_mb": resolved_admission["host_total_ram_mb"],
            "host_cpu_count": resolved_admission["host_cpu_count"],
            "ram_headroom_mb": resolved_admission["ram_headroom_mb"],
            "ram_budget_concurrency": resolved_admission["ram_budget_concurrency"],
            "pressure_throttled": runtime_metrics["pressure_throttled"],
            "pressure_events": runtime_metrics["pressure_events"],
            "min_observed_free_ram_mb": runtime_metrics["min_observed_free_ram_mb"],
            "domain_rate_limit_events": runtime_metrics["domain_rate_limit_events"],
            "max_per_domain": effective_max_per_domain,
            "max_in_flight": max_in_flight,
            "per_domain_peak": per_domain_peak,
            "parallel_elapsed_ms": parallel_elapsed_ms,
            "estimated_serial_ms": estimated_serial_ms,
            "wall_clock_speedup_x": wall_clock_speedup_x,
            "serial_mode": serial_mode,
            "bridge_used": bridge_used,
            "bridge_fallback_reason": bridge_fallback_reason,
            "source_kind_counts": source_kind_counts,
        },
    }
    if use_cache and cache_key is not None:
        payload["cache_hit"] = False
        payload["cache_key"] = cache_key
        write_cache(cache_dir, cache_key, payload)
    return payload


def scout_urls(
    urls: list[str],
    *,
    mode: str = "auto",
    browser_path: str = "",
    timeout_s: float = DEFAULT_PER_TAB_TIMEOUT_S,
    max_concurrency: int | None = None,
    mock_transport: MockScoutCDPTransport | None = None,
    cache_dir: str | Path | None = None,
    cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
    no_cache: bool = False,
    strict_robots: bool = True,
    farm_wall_clock_s: float = DEFAULT_FARM_WALL_CLOCK_S,
    per_tab_timeout_s: float | None = None,
    allow_private: bool = False,
    resolver: Callable[[str], Any] | None = None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None = None,
    hyper_parallel: bool = False,
    max_per_domain: int | None = None,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Scout *urls* concurrently over CDP and return structured research capsules."""
    effective_timeout_s = float(per_tab_timeout_s if per_tab_timeout_s is not None else timeout_s)
    resolved_admission = resolve_effective_concurrency(
        max_concurrency,
        source_count=len(urls) or None,
        resource_probe=resource_probe,
        mode=mode,
    )
    clamped_concurrency = int(resolved_admission["effective_concurrency"])
    if hyper_parallel:
        effective_max_per_host: int | None = (
            max(1, int(max_per_domain))
            if max_per_domain is not None
            else DEFAULT_MAX_PER_DOMAIN
        )
    else:
        effective_max_per_host = (
            max(1, int(max_per_domain))
            if max_per_domain is not None
            else MAX_CONCURRENCY_PER_HOST
        )
    resolved_browser = find_browser_binary(browser_path)
    if mode == "auto":
        effective_mode = "live" if (resolved_browser and _websockets_available()) else "mock"
    else:
        effective_mode = mode

    use_cache = (not no_cache) and (cache_dir is not None)
    cache_key: str | None = None
    if use_cache:
        cache_key = compute_cache_key(
            urls,
            mode=effective_mode,
            browser_path=resolved_browser if effective_mode == "live" else "",
            timeout_s=effective_timeout_s,
            max_concurrency=clamped_concurrency,
        )
        cached = read_cache(cache_dir, cache_key, ttl_s=cache_ttl_s)
        if cached is not None:
            cached["cache_hit"] = True
            cached["cache_key"] = cache_key
            return cached

    if effective_mode == "live":
        if not resolved_browser:
            raise RuntimeError("No Chromium/Edge binary found for live CDP research scout")
        if not _websockets_available():
            raise RuntimeError("Python package 'websockets' is required for live CDP research scout")
        capsules = asyncio.run(
            _scout_urls_live(
                urls,
                browser_path=resolved_browser,
                timeout_s=effective_timeout_s,
                max_concurrency=clamped_concurrency,
                max_per_host=effective_max_per_host,
                farm_wall_clock_s=farm_wall_clock_s,
                strict_robots=strict_robots,
                allow_private=allow_private,
                resolver=resolver,
                robots_fetcher=robots_fetcher,
                resource_probe=resource_probe,
                ram_headroom_mb=resolved_admission["ram_headroom_mb"],
            )
        )
    else:
        capsules = asyncio.run(
            _scout_urls_mock(
                urls,
                timeout_s=effective_timeout_s,
                max_concurrency=clamped_concurrency,
                max_per_host=effective_max_per_host,
                farm_wall_clock_s=farm_wall_clock_s,
                strict_robots=strict_robots,
                allow_private=allow_private,
                resolver=resolver,
                robots_fetcher=robots_fetcher,
                mock_transport=mock_transport,
                resource_probe=resource_probe,
                ram_headroom_mb=resolved_admission["ram_headroom_mb"],
            )
        )

    err_count = sum(1 for c in capsules if c.get("error"))
    ok_count = len(capsules) - err_count
    payload: dict[str, Any] = {
        "tool": "cul_research_scout",
        "mode": effective_mode,
        "honesty_label": "live_verified" if (effective_mode == "live" and ok_count > 0) else "unit_verified",
        "urls_requested": len(urls),
        "urls_succeeded": ok_count,
        "urls_failed": err_count,
        "capsules": capsules,
    }
    if use_cache and cache_key is not None:
        payload["cache_hit"] = False
        payload["cache_key"] = cache_key
        write_cache(cache_dir, cache_key, payload)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Concurrent multi-tab CDP research scout for fractalpus.ghost_hands.cdp_channel"
    )
    parser.add_argument(
        "--urls",
        nargs="*",
        default=None,
        help="Target URLs (space- or comma-separated)",
    )
    parser.add_argument(
        "--urls-file",
        default=None,
        help="Path to JSON file containing a list of URLs or {'urls': [...]}",
    )
    parser.add_argument(
        "--mode",
        choices=("mock", "http", "live", "ghost_hands", "auto"),
        default="auto",
        help="Scout mode: auto (default), mock, http, live, or ghost_hands",
    )
    parser.add_argument(
        "--out",
        default="",
        help="Optional path to write formatted JSON output",
    )
    parser.add_argument(
        "--browser-path",
        default="",
        help="Optional explicit path to Chromium/Edge binary for live mode",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_PER_TAB_TIMEOUT_S,
        help=f"Per-command timeout in seconds (default: {DEFAULT_PER_TAB_TIMEOUT_S})",
    )
    parser.add_argument(
        "--max-concurrency",
        type=int,
        default=None,
        help=(
            "Maximum concurrent sources (default: live-RAM-adaptive unbounded; "
            "explicit positive integers are honored verbatim)"
        ),
    )
    parser.add_argument(
        "--hyper-parallel",
        action="store_true",
        default=False,
        help="Enable hyper-parallel scouting with live OS RAM/CPU dynamic admission control",
    )
    parser.add_argument(
        "--max-per-domain",
        type=int,
        default=None,
        help=f"Per-domain politeness concurrency limit (default: {DEFAULT_MAX_PER_DOMAIN} in hyper-parallel mode; overridable to any positive int)",
    )
    parser.add_argument(
        "--unlimited-per-domain",
        action="store_true",
        default=False,
        help="Disable per-domain concurrency limiting (max_per_domain=None)",
    )
    parser.add_argument(
        "--strict-robots",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enforce robots.txt fail-closed checks (default: enabled)",
    )
    parser.add_argument(
        "--cache-dir",
        default="",
        help="Optional directory for content-hashed research capsule cache",
    )
    parser.add_argument(
        "--cache-ttl",
        type=float,
        default=DEFAULT_CACHE_TTL_S,
        help=f"Cache TTL in seconds (default: {int(DEFAULT_CACHE_TTL_S)})",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass the cache for this run",
    )
    parser.add_argument(
        "--refresh-pyramid",
        action="store_true",
        default=False,
        help="Refresh the bi-temporal prior-art pyramid JSONL with scout results",
    )
    parser.add_argument(
        "--pyramid-path",
        default=DEFAULT_PYRAMID_PATH,
        help=f"Path to bi-temporal prior-art pyramid JSONL (default: {DEFAULT_PYRAMID_PATH})",
    )
    args = parser.parse_args(argv)

    target_urls = load_urls(urls=args.urls, urls_file=args.urls_file)
    if args.hyper_parallel or args.mode in ("http", "ghost_hands"):
        eff_max_per_domain: int | None = (
            None
            if args.unlimited_per_domain
            else (
                args.max_per_domain
                if args.max_per_domain is not None
                else DEFAULT_MAX_PER_DOMAIN
            )
        )
        payload = scout_sources_hyper_parallel(
            target_urls,
            mode=args.mode,
            browser_path=args.browser_path,
            timeout_s=args.timeout,
            max_concurrency=args.max_concurrency,
            max_per_domain=eff_max_per_domain,
            strict_robots=args.strict_robots,
            cache_dir=args.cache_dir or None,
            cache_ttl_s=args.cache_ttl,
            no_cache=args.no_cache,
        )
    else:
        eff_max_per_domain = None if args.unlimited_per_domain else args.max_per_domain
        payload = scout_urls(
            target_urls,
            mode=args.mode,
            browser_path=args.browser_path,
            timeout_s=args.timeout,
            max_concurrency=args.max_concurrency,
            strict_robots=args.strict_robots,
            cache_dir=args.cache_dir or None,
            cache_ttl_s=args.cache_ttl,
            no_cache=args.no_cache,
            hyper_parallel=False,
            max_per_domain=eff_max_per_domain,
        )
    if args.refresh_pyramid:
        pyramid_sources = [
            {
                "url": str(cap.get("final_url") or cap.get("url") or ""),
                "title": str(cap.get("title") or ""),
                "text": "\n".join(
                    [
                        *(str(h) for h in (cap.get("headings") or [])),
                        *(str(tb) for tb in (cap.get("text_blocks") or [])),
                    ]
                ),
                "status": str(cap.get("status") or (STATUS_ERROR if cap.get("error") else STATUS_OK)),
            }
            for cap in (payload.get("capsules") or [])
        ]
        payload["pyramid_refresh"] = refresh_pyramid(
            pyramid_sources,
            pyramid_path=args.pyramid_path,
        )
    text = json.dumps(payload, indent=2)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
