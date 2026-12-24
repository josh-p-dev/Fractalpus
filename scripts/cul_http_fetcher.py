"""Safe static HTTP fetcher with SSRF/redirect re-validation and HTML sanitization.

Pure Python 3.10+ stdlib only. Zero ``sys.path`` mutations.
"""

from __future__ import annotations

import hashlib
import importlib.util
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from html.parser import HTMLParser
from pathlib import Path
from types import ModuleType
from typing import Any

_CHUNK_SIZE = 65536
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_SKIP_CONTENT_TAGS = frozenset({"script", "style", "noscript", "template"})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "details",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "summary",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "tr",
        "ul",
    }
)

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]+")
_WHITESPACE_RE = re.compile(r"\s+")
_CHARSET_RE = re.compile(r"charset\s*=\s*['\"]?([A-Za-z0-9._-]+)", re.IGNORECASE)
_SCRIPT_TAG_RE = re.compile(r"<script\b", re.IGNORECASE)
_SPA_ROOT_RE = re.compile(
    r"<(?:div|main)\b[^>]*\bid\s*=\s*['\"](?:root|app|__next|__nuxt|svelte|ember-application)['\"][^>]*>",
    re.IGNORECASE,
)
_NEXT_DATA_RE = re.compile(r"id\s*=\s*['\"]__NEXT_DATA__['\"]", re.IGNORECASE)


def _get_sibling_loader() -> ModuleType:
    """Load ``_sibling_loader`` cleanly without mutating ``sys.path``."""
    if __package__:
        try:
            from . import _sibling_loader

            return _sibling_loader
        except ImportError:
            pass
    existing = sys.modules.get("_sibling_loader")
    if existing is not None:
        return existing
    loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
    spec = importlib.util.spec_from_file_location("_sibling_loader", loader_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load _sibling_loader from {loader_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["_sibling_loader"] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop("_sibling_loader", None)
        raise
    return module


def _load_url_guard() -> ModuleType:
    loader = _get_sibling_loader()
    return loader.load_sibling_module(
        "cul_url_guard",
        base_dir=Path(__file__).resolve().parent,
    )


def _strip_zero_width(value: str) -> str:
    return _ZERO_WIDTH_RE.sub("", value)


def _collapse_ws(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", _strip_zero_width(value)).strip()


class _SanitizingHTMLParser(HTMLParser):
    """Stdlib HTML parser that strips script/style/noscript/template and zero-width chars."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_stack: list[str] = []
        self._in_title = False
        self._title_parts: list[str] = []

        self._heading_stack: list[str] = []
        self._heading_parts: list[str] = []
        self.headings: list[str] = []

        self._block_parts: list[str] = []
        self.text_blocks: list[str] = []

        self._in_pre = False
        self._in_code = False
        self._code_parts: list[str] = []
        self.code_blocks: list[str] = []

        self._link_href: str | None = None
        self._link_parts: list[str] = []
        self.links: list[dict[str, str]] = []

    def _flush_block(self) -> None:
        if not self._block_parts:
            return
        text = _collapse_ws(" ".join(self._block_parts))
        self._block_parts.clear()
        if text:
            self.text_blocks.append(text)

    def _flush_heading(self) -> None:
        if not self._heading_parts:
            return
        text = _collapse_ws(" ".join(self._heading_parts))
        self._heading_parts.clear()
        if text:
            self.headings.append(text)

    def _flush_code(self) -> None:
        if not self._code_parts:
            return
        raw_code = _strip_zero_width("".join(self._code_parts)).strip("\r\n")
        self._code_parts.clear()
        if raw_code.strip():
            self.code_blocks.append(raw_code)

    def _flush_link(self) -> None:
        if self._link_href is None:
            return
        href = _strip_zero_width(self._link_href).strip()
        text = _collapse_ws(" ".join(self._link_parts))
        self._link_href = None
        self._link_parts.clear()
        if href:
            self.links.append({"href": href, "text": text})

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _SKIP_CONTENT_TAGS:
            self._skip_stack.append(t)
            return
        if self._skip_stack:
            return

        if t in _BLOCK_TAGS:
            self._flush_block()

        if t == "title":
            self._in_title = True
        elif t in _HEADING_TAGS:
            self._heading_stack.append(t)
        elif t == "pre":
            self._in_pre = True
            self._code_parts.clear()
        elif t == "code":
            self._in_code = True
            if not self._in_pre:
                self._code_parts.clear()
        elif t == "a":
            if self._link_href is not None:
                self._flush_link()
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            href = attr_map.get("href", "").strip()
            if href:
                self._link_href = href
                self._link_parts.clear()

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._skip_stack:
            if t == self._skip_stack[-1]:
                self._skip_stack.pop()
            elif t in self._skip_stack:
                while self._skip_stack:
                    popped = self._skip_stack.pop()
                    if popped == t:
                        break
            return

        if t == "title":
            self._in_title = False
        elif t in _HEADING_TAGS and self._heading_stack:
            if self._heading_stack[-1] == t:
                self._heading_stack.pop()
            else:
                self._heading_stack.clear()
            if not self._heading_stack:
                self._flush_heading()
        elif t == "pre":
            if self._in_pre:
                self._flush_code()
                self._in_pre = False
        elif t == "code":
            if self._in_code and not self._in_pre:
                self._flush_code()
            self._in_code = False
        elif t == "a":
            self._flush_link()

        if t in _BLOCK_TAGS:
            self._flush_block()

    def handle_data(self, data: str) -> None:
        if self._skip_stack:
            return
        cleaned = _strip_zero_width(data)
        if not cleaned:
            return

        if self._in_title:
            self._title_parts.append(cleaned)
            return

        if self._heading_stack:
            self._heading_parts.append(cleaned)
        if self._in_pre or self._in_code:
            self._code_parts.append(cleaned)
        if self._link_href is not None:
            self._link_parts.append(cleaned)
        self._block_parts.append(cleaned)

    def finalize(self) -> dict[str, Any]:
        self._flush_heading()
        self._flush_code()
        self._flush_link()
        self._flush_block()
        title = _collapse_ws(" ".join(self._title_parts))
        return {
            "title": title,
            "headings": self.headings,
            "text_blocks": self.text_blocks,
            "code_blocks": self.code_blocks,
            "links": self.links,
            "text": "\n".join(self.text_blocks),
        }


def sanitize_html(raw_html: str) -> dict[str, Any]:
    """Parse and sanitize HTML using stdlib ``HTMLParser`` only."""
    parser = _SanitizingHTMLParser()
    parser.feed(raw_html or "")
    parser.close()
    return parser.finalize()


def looks_like_spa_shell(raw_html: str, sanitized: Mapping[str, Any]) -> bool:
    """Heuristically detect client-rendered SPA shell pages."""
    html = raw_html or ""
    visible_text = str(sanitized.get("text", "") or "").strip()
    visible_len = len(visible_text)
    if visible_len >= 200:
        return False

    script_count = len(_SCRIPT_TAG_RE.findall(html))
    has_spa_root = bool(_SPA_ROOT_RE.search(html))
    has_next_data = bool(_NEXT_DATA_RE.search(html))

    if has_spa_root and visible_len < 200:
        return True
    if has_next_data and visible_len < 120:
        return True
    if script_count >= 2 and visible_len < 120:
        return True
    if script_count >= 1 and visible_len == 0 and len(html) > 200:
        return True
    return False


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disable automatic redirects so every hop is re-validated by ``cul_url_guard``."""

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


def _default_opener(req: urllib.request.Request, *, timeout: float) -> Any:
    opener = urllib.request.build_opener(_NoRedirectHandler())
    return opener.open(req, timeout=timeout)


def _get_header(headers: Any, name: str) -> str:
    if headers is None:
        return ""
    if hasattr(headers, "get"):
        value = headers.get(name)
        if value is not None:
            return str(value)
        value = headers.get(name.lower())
        if value is not None:
            return str(value)
    if isinstance(headers, Mapping):
        lower = name.lower()
        for k, v in headers.items():
            if str(k).lower() == lower:
                return str(v)
    return ""


def _extract_charset(content_type: str) -> str:
    if not content_type:
        return "utf-8"
    match = _CHARSET_RE.search(content_type)
    if match:
        candidate = match.group(1).strip()
        if candidate:
            return candidate
    return "utf-8"


def _read_capped_bytes(response: Any, max_bytes: int) -> bytes:
    if max_bytes <= 0:
        return b""
    chunks: list[bytes] = []
    total = 0
    while total < max_bytes:
        to_read = min(_CHUNK_SIZE, max_bytes - total)
        chunk = response.read(to_read)
        if not chunk:
            break
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8", errors="replace")
        if total + len(chunk) > max_bytes:
            chunk = chunk[: max_bytes - total]
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _close_quietly(response: Any) -> None:
    close = getattr(response, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _extract_status(response: Any) -> int | None:
    status = getattr(response, "status", None)
    if isinstance(status, int):
        return status
    code = getattr(response, "code", None)
    if isinstance(code, int):
        return code
    getcode = getattr(response, "getcode", None)
    if callable(getcode):
        value = getcode()
        if isinstance(value, int):
            return value
    return None


def _extract_headers(response: Any) -> Any:
    headers = getattr(response, "headers", None)
    if headers is not None:
        return headers
    info = getattr(response, "info", None)
    if callable(info):
        return info()
    return None


def _make_result(
    *,
    url: str,
    final_url: str,
    http_status: int | None,
    start: float,
    byte_count: int = 0,
    content_sha256: str = "",
    sanitized: Mapping[str, Any] | None = None,
    error: str | None = None,
    block_reason: str | None = None,
    is_spa_shell: bool = False,
) -> dict[str, Any]:
    s = sanitized or {}
    return {
        "url": url,
        "final_url": final_url,
        "http_status": http_status,
        "byte_count": byte_count,
        "content_sha256": content_sha256,
        "title": str(s.get("title", "")),
        "headings": list(s.get("headings", [])),
        "text_blocks": list(s.get("text_blocks", [])),
        "code_blocks": list(s.get("code_blocks", [])),
        "links": list(s.get("links", [])),
        "text": str(s.get("text", "")),
        "error": error,
        "block_reason": block_reason,
        "is_spa_shell": is_spa_shell,
        "elapsed_ms": max(0.0, (time.perf_counter() - start) * 1000.0),
    }


def _format_guard_error(reason: str | None, detail: str | None) -> str:
    r = reason or "BLOCKED"
    d = (detail or "").strip()
    return f"{r}: {d}" if d else r


def fetch_static_url(
    url: str,
    *,
    timeout_s: float = 15.0,
    max_bytes: int = 2 * 1024 * 1024,
    max_redirects: int = 5,
    strict_robots: bool = True,
    allow_private: bool = False,
    user_agent: str = "FractalpusScout/3.0",
    opener: Callable[..., Any] | None = None,
    resolver: Callable[[str], Sequence[str]] | None = None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """Fetch a URL safely with per-hop SSRF/robots validation and HTML sanitization."""
    start = time.perf_counter()
    guard = _load_url_guard()

    initial_check = guard.guard_url(
        url,
        strict_robots=strict_robots,
        allow_private=allow_private,
        user_agent=user_agent,
        resolver=resolver,
        robots_fetcher=robots_fetcher,
    )
    if not initial_check.allowed:
        return _make_result(
            url=url,
            final_url=initial_check.normalized_url or url,
            http_status=None,
            start=start,
            error=_format_guard_error(initial_check.reason, initial_check.detail),
            block_reason=initial_check.reason,
        )

    active_opener = opener if opener is not None else _default_opener
    current_url = initial_check.normalized_url or url
    redirects_done = 0

    while True:
        req = urllib.request.Request(
            current_url,
            headers={
                "User-Agent": user_agent,
                "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
            },
        )

        response: Any = None
        try:
            response = active_opener(req, timeout=timeout_s)
        except urllib.error.HTTPError as exc:
            response = exc
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            return _make_result(
                url=url,
                final_url=current_url,
                http_status=None,
                start=start,
                error=f"fetch_error: {exc}",
                block_reason=None,
            )

        try:
            http_status = _extract_status(response)
            headers = _extract_headers(response)
            location = _get_header(headers, "Location").strip()

            if http_status in _REDIRECT_STATUSES and location:
                if redirects_done >= max_redirects:
                    return _make_result(
                        url=url,
                        final_url=current_url,
                        http_status=http_status,
                        start=start,
                        error=f"too_many_redirects: exceeded max_redirects={max_redirects}",
                        block_reason=None,
                    )
                next_url = urllib.parse.urljoin(current_url, location)
                hop_check = guard.guard_url(
                    next_url,
                    strict_robots=strict_robots,
                    allow_private=allow_private,
                    user_agent=user_agent,
                    resolver=resolver,
                    robots_fetcher=robots_fetcher,
                )
                if not hop_check.allowed:
                    return _make_result(
                        url=url,
                        final_url=next_url,
                        http_status=http_status,
                        start=start,
                        error=_format_guard_error(hop_check.reason, hop_check.detail),
                        block_reason=hop_check.reason,
                    )
                current_url = hop_check.normalized_url or next_url
                redirects_done += 1
                continue

            raw_bytes = _read_capped_bytes(response, max_bytes)
        finally:
            _close_quietly(response)

        byte_count = len(raw_bytes)
        content_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        charset = _extract_charset(_get_header(headers, "Content-Type"))
        try:
            decoded = raw_bytes.decode(charset, errors="replace")
        except LookupError:
            decoded = raw_bytes.decode("utf-8", errors="replace")

        sanitized = sanitize_html(decoded)
        is_spa = looks_like_spa_shell(decoded, sanitized)

        block = guard.detect_access_block(
            http_status=http_status,
            url=current_url,
            title=sanitized["title"],
            text=sanitized["text"],
            html=decoded,
        )
        block_reason: str | None = None
        error: str | None = None
        if block.blocked:
            block_reason = block.reason
            error = block.detail or block.reason
        elif http_status is not None and http_status >= 400:
            error = f"http_error: status={http_status}"

        return _make_result(
            url=url,
            final_url=current_url,
            http_status=http_status,
            start=start,
            byte_count=byte_count,
            content_sha256=content_sha256,
            sanitized=sanitized,
            error=error,
            block_reason=block_reason,
            is_spa_shell=is_spa,
        )


__all__ = [
    "fetch_static_url",
    "looks_like_spa_shell",
    "sanitize_html",
]
