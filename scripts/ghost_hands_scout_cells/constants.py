"""Constants, regexes, JS extraction snippets, and legacy compat slots for the research scout."""

from __future__ import annotations

import re
from typing import Any

DEFAULT_CACHE_TTL_S = 3600.0

# Legacy ghost_hands.cdp_channel and ghost_hands.pool_scheduler were consolidated
# into the 8-module core (browser_farm / orchestrator / seat_runtime).
CDPChannelManager: Any = None
OwnedBrowser: Any = None
TargetAllowlist: Any = None
WebSocketCDPTransport: Any = None
find_chromium_executable: Any = None
PoolScheduler: Any = None

# R6 dynamic concurrency / timeout / size bounds (zero invented static caps)
DEFAULT_CONCURRENCY_BUDGET: int | None = None
MAX_CONCURRENCY_PER_HOST: int = 2
MIN_HOST_INTERVAL_MS = 500
DEFAULT_PER_TAB_TIMEOUT_S = 15.0
DEFAULT_FARM_WALL_CLOCK_S = 120.0
WS_MAX_SIZE_BYTES = 16 * 1024 * 1024

# Hyper-parallel SOTA research engine bounds & constants
HYPER_PARALLEL_DEFAULT_SOURCES: int | None = None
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
