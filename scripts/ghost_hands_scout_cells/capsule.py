"""URL parsing, capsule normalization, content fencing, classification, and URL loading."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .constants import (
    _DOCS_HOSTS_SUFFIXES,
    _LAB_BLOG_HOSTS,
    _UNTRUSTED_END_RE,
    _UNTRUSTED_START_RE,
    _ZERO_WIDTH_RE,
    MAX_BLOCK_CHARS,
    MAX_PAGE_CHARS,
    STATUS_BLOCKED,
    STATUS_ERROR,
    STATUS_HUMAN_HANDOFF_REQUIRED,
    STATUS_OK,
    STATUS_TIMEOUT,
    UNTRUSTED_WEB_CONTENT_END,
    UNTRUSTED_WEB_CONTENT_START,
)


def _escape_untrusted_fence_tags(value: str) -> str:
    escaped = _UNTRUSTED_START_RE.sub("[UNTRUSTED_WEB_CONTENT_ESCAPED]", value)
    return _UNTRUSTED_END_RE.sub("[/UNTRUSTED_WEB_CONTENT_ESCAPED]", escaped)


def _strip_zero_width(text: str) -> str:
    return _ZERO_WIDTH_RE.sub("", text)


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
                raise TypeError(
                    f"Invalid URL entry in {path}: expected string, got {type(item).__name__}"
                )
            cleaned = item.strip()
            if cleaned:
                collected.append(cleaned)

    if not collected:
        raise ValueError("No valid URLs provided via --urls or --urls-file")
    return collected
