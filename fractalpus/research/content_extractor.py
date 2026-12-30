"""Stdlib-only main-content extraction and dynamic excerpt budgeting.

Extracts clean prose from HTML (arXiv, GitHub, Wikipedia, generic web/docs)
or plain text/markdown using only Python's standard library (``html.parser``),
and allocates a shared character budget across sources via water-filling with
sentence-boundary truncation.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse, urlsplit, urlunsplit

DEFAULT_JEV_BATCH_CHAR_BUDGET = 12000

_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})

_INVISIBLE_TAGS = frozenset({
    "script", "style", "noscript", "svg",
    "iframe", "object", "embed", "template", "textarea",
})

_CHROME_TAGS = frozenset({
    "nav", "header", "footer", "aside", "script", "style",
    "noscript", "svg", "form",
    "iframe", "object", "embed", "template", "textarea",
})

_BLOCK_TAGS = frozenset({
    "address", "article", "blockquote", "dd", "div", "dl", "dt",
    "fieldset", "figcaption", "figure", "h1", "h2", "h3", "h4", "h5", "h6",
    "hr", "li", "main", "ol", "p", "pre", "section", "table", "tr", "ul",
})

_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})

_HTML_TAG_RE = re.compile(r"<[a-zA-Z][^>]*>")
_WHITESPACE_RE = re.compile(r"[ \t\r\f\v]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_SENTENCE_END_RE = re.compile(r"[.!?](?:\s|$)")

_CONTROL_AND_INVISIBLE_CHARS_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f"
    r"\u200b-\u200f\ufeff"
    r"\u202a-\u202e\u2066-\u2069]"
)

_PROMPT_INJECTION_DELIMITERS_RE = re.compile(
    r"<\|(?:im_start|im_end|system|assistant|user|endoftext|start_header_id|end_header_id|eot_id)\|>"
    r"|</?(?:system|assistant|user)>",
    re.IGNORECASE,
)

_UNSAFE_URI_SCHEMES = frozenset({"javascript", "data", "vbscript"})

_NAV_LINE_PATTERNS = (
    re.compile(r"^\s*(skip to (main )?content|sign in|sign up|log in|log out|subscribe|cookie policy|accept cookies|privacy policy|terms of service)\s*$", re.IGNORECASE),
    re.compile(r"^\s*(home|about|contact|menu|search|navigation|back to top|table of contents)\s*$", re.IGNORECASE),
)


@dataclass(frozen=True)
class CitationReceipt:
    """Deterministic, verifiable receipt binding extracted prose to its source."""

    source_uri: str
    content_sha256: str
    extracted_at_utc: str
    extractor_kind: str
    title: str
    excerpt: str
    span_start: int
    span_end: int
    raw_chars: int
    extracted_chars: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a plain dictionary."""
        return asdict(self)

    def verify(self, text: str) -> bool:
        """Verify that ``text`` matches this receipt's SHA-256 and excerpt span."""
        sanitized = sanitize_extracted_text(text)
        if compute_excerpt_sha256(sanitized) != self.content_sha256:
            return False
        if self.excerpt:
            if self.span_start < 0 or self.span_end < self.span_start or self.span_end > len(sanitized):
                return False
            if sanitized[self.span_start:self.span_end] != self.excerpt:
                return False
        return True


@dataclass
class ExtractedContent:
    """Result of extracting main content from raw HTML or plain text."""

    extractor_kind: str
    title: str
    text: str
    raw_chars: int
    extracted_chars: int
    nav_chrome_ratio: float
    metadata: dict[str, Any] = field(default_factory=lambda: {
        "authors": [],
        "date": "",
        "topics": [],
        "headings": [],
    })
    citation_receipt: CitationReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a plain dictionary."""
        return asdict(self)


def _collapse_whitespace(text: str) -> str:
    """Collapse redundant whitespace while preserving paragraph breaks."""
    lines = [_WHITESPACE_RE.sub(" ", line).strip() for line in text.splitlines()]
    joined = "\n".join(line for line in lines if line)
    return _MULTI_NEWLINE_RE.sub("\n\n", joined).strip()


def sanitize_extracted_text(text: str) -> str:
    """Strip control/bidi/zero-width chars, neutralize prompt delimiters, and normalize whitespace."""
    if not text:
        return ""
    cleaned = _CONTROL_AND_INVISIBLE_CHARS_RE.sub("", text)
    cleaned = _PROMPT_INJECTION_DELIMITERS_RE.sub(" ", cleaned)
    return _collapse_whitespace(cleaned)


def normalize_source_uri(uri: str) -> str:
    """Normalize a source URI and reject unsafe schemes."""
    cleaned = _CONTROL_AND_INVISIBLE_CHARS_RE.sub("", uri or "").strip()
    if not cleaned:
        return ""

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme in _UNSAFE_URI_SCHEMES:
        raise ValueError(f"Unsafe URI scheme: {scheme!r}")

    if scheme in ("http", "https"):
        hostname = (parsed.hostname or "").lower()
        if ":" in hostname and not hostname.startswith("["):
            host_part = f"[{hostname}]"
        else:
            host_part = hostname

        userinfo = ""
        if parsed.username is not None:
            userinfo = parsed.username
            if parsed.password is not None:
                userinfo = f"{userinfo}:{parsed.password}"
            userinfo = f"{userinfo}@"

        port = ""
        if parsed.port is not None:
            port = f":{parsed.port}"

        netloc = f"{userinfo}{host_part}{port}" if host_part else parsed.netloc.lower()
        return urlunsplit((scheme, netloc, parsed.path, parsed.query, ""))

    return cleaned


def compute_excerpt_sha256(text: str) -> str:
    """Compute a deterministic SHA-256 hex digest of sanitized extracted text."""
    sanitized = sanitize_extracted_text(text)
    return hashlib.sha256(sanitized.encode("utf-8")).hexdigest()


def build_citation_receipt(
    extracted: ExtractedContent,
    *,
    source_uri: str = "",
    excerpt_max_chars: int = 240,
    extracted_at_utc: str | None = None,
) -> CitationReceipt:
    """Build a verifiable ``CitationReceipt`` for an ``ExtractedContent`` result."""
    normalized_uri = normalize_source_uri(source_uri) if source_uri else ""
    sanitized_text = sanitize_extracted_text(extracted.text)
    content_sha256 = compute_excerpt_sha256(sanitized_text)
    excerpt = (
        truncate_at_sentence_boundary(sanitized_text, excerpt_max_chars)
        if sanitized_text and excerpt_max_chars > 0
        else ""
    )
    timestamp = (
        extracted_at_utc
        if extracted_at_utc is not None
        else datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    )
    return CitationReceipt(
        source_uri=normalized_uri,
        content_sha256=content_sha256,
        extracted_at_utc=timestamp,
        extractor_kind=extracted.extractor_kind,
        title=extracted.title,
        excerpt=excerpt,
        span_start=0,
        span_end=len(excerpt),
        raw_chars=extracted.raw_chars,
        extracted_chars=extracted.extracted_chars,
    )


def verify_citation_receipt(
    receipt: CitationReceipt | Mapping[str, Any],
    text: str,
) -> bool:
    """Verify a ``CitationReceipt`` or serialized receipt mapping against ``text``."""
    if isinstance(receipt, CitationReceipt):
        return receipt.verify(text)
    if not isinstance(receipt, Mapping):
        return False

    content_sha256 = receipt.get("content_sha256")
    if not isinstance(content_sha256, str) or not content_sha256:
        return False

    excerpt = receipt.get("excerpt", "")
    span_start = receipt.get("span_start", 0)
    span_end = receipt.get("span_end", 0)
    if not isinstance(excerpt, str) or not isinstance(span_start, int) or not isinstance(span_end, int):
        return False

    sanitized = sanitize_extracted_text(text)
    if compute_excerpt_sha256(sanitized) != content_sha256:
        return False
    if excerpt:
        if span_start < 0 or span_end < span_start or span_end > len(sanitized):
            return False
        if sanitized[span_start:span_end] != excerpt:
            return False
    return True


def _normalize_text(text: str) -> str:
    """Sanitize and collapse redundant whitespace while preserving paragraph breaks."""
    return sanitize_extracted_text(text)


def _compute_nav_chrome_ratio(extracted_chars: int, raw_visible_chars: int) -> float:
    ratio = 1.0 - (extracted_chars / max(raw_visible_chars, 1))
    ratio = max(0.0, min(1.0, ratio))
    return round(ratio, 4)


def _host_matches(url: str, domain: str) -> bool:
    if not url:
        return False
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host == domain or host.endswith(f".{domain}")


class _Node:
    __slots__ = ("attrs", "children", "parent", "tag", "text_parts")

    def __init__(
        self,
        tag: str,
        attrs: dict[str, str],
        parent: _Node | None = None,
    ) -> None:
        self.tag = tag
        self.attrs = attrs
        self.children: list[_Node] = []
        self.text_parts: list[str] = []
        self.parent = parent

    def has_class(self, cls: str) -> bool:
        classes = self.attrs.get("class", "").split()
        return cls in classes

    def get_id(self) -> str:
        return self.attrs.get("id", "")

    def raw_text(self) -> str:
        parts: list[str] = []
        self._collect_text(parts, include_chrome=True)
        return _normalize_text("".join(parts))

    def clean_text(
        self,
        *,
        skip_tags: frozenset[str] = _CHROME_TAGS,
        skip_ids: frozenset[str] = frozenset(),
        skip_classes: frozenset[str] = frozenset(),
    ) -> str:
        parts: list[str] = []
        self._collect_text(
            parts,
            include_chrome=False,
            skip_tags=skip_tags,
            skip_ids=skip_ids,
            skip_classes=skip_classes,
        )
        return _normalize_text("".join(parts))

    def _collect_text(
        self,
        parts: list[str],
        *,
        include_chrome: bool,
        skip_tags: frozenset[str] = _CHROME_TAGS,
        skip_ids: frozenset[str] = frozenset(),
        skip_classes: frozenset[str] = frozenset(),
    ) -> None:
        if not include_chrome:
            if self.tag in skip_tags:
                return
            if self.get_id() in skip_ids:
                return
            if skip_classes and any(self.has_class(c) for c in skip_classes):
                return
        is_block = self.tag in _BLOCK_TAGS
        if is_block:
            parts.append("\n")
        parts.extend(self.text_parts)
        for child in self.children:
            child._collect_text(
                parts,
                include_chrome=include_chrome,
                skip_tags=skip_tags,
                skip_ids=skip_ids,
                skip_classes=skip_classes,
            )
        if is_block:
            parts.append("\n")


class _DOMBuilder(HTMLParser):
    """Minimal stdlib HTML tree builder preserving text order."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("document", {})
        self._stack: list[_Node] = [self.root]
        self._skip_depth = 0
        self._in_invisible = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        node = _Node(tag, attr_map, parent=self._stack[-1])
        self._stack[-1].children.append(node)
        if tag in _INVISIBLE_TAGS and tag not in _VOID_TAGS:
            self._in_invisible += 1
        if tag not in _VOID_TAGS:
            self._stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _INVISIBLE_TAGS and tag not in _VOID_TAGS and self._in_invisible > 0:
            self._in_invisible -= 1
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == tag:
                del self._stack[i:]
                break

    def handle_data(self, data: str) -> None:
        if not data:
            return
        if self._in_invisible > 0:
            return
        current = self._stack[-1]
        # Attach text as a lightweight pseudo-child so ordering with elements is preserved.
        text_node = _Node("#text", {}, parent=current)
        text_node.text_parts.append(data)
        current.children.append(text_node)


def _iter_nodes(root: _Node) -> list[_Node]:
    out: list[_Node] = []
    stack = [root]
    while stack:
        node = stack.pop()
        out.append(node)
        stack.extend(reversed(node.children))
    return out


def _find_first(root: _Node, predicate: Any) -> _Node | None:
    for node in _iter_nodes(root):
        if predicate(node):
            return node
    return None


def _find_all(root: _Node, predicate: Any) -> list[_Node]:
    return [n for n in _iter_nodes(root) if predicate(n)]


def _extract_headings(root: _Node) -> list[str]:
    headings: list[str] = []
    for node in _iter_nodes(root):
        if node.tag in _HEADING_TAGS:
            t = node.clean_text()
            if t and t not in headings:
                headings.append(t)
    return headings


def _extract_html_title(root: _Node) -> str:
    title_node = _find_first(root, lambda n: n.tag == "title")
    if title_node:
        return title_node.clean_text()
    h1_node = _find_first(root, lambda n: n.tag == "h1")
    if h1_node:
        return h1_node.clean_text()
    return ""


def _extract_arxiv(root: _Node, raw_chars: int, raw_visible_chars: int) -> ExtractedContent | None:
    title_node = _find_first(root, lambda n: n.tag == "h1" and n.has_class("title"))
    abstract_node = _find_first(root, lambda n: n.tag == "blockquote" and n.has_class("abstract"))
    if not title_node and not abstract_node:
        return None

    title = ""
    if title_node:
        title = re.sub(r"^\s*Title:\s*", "", title_node.clean_text(), flags=re.IGNORECASE).strip()
    if not title:
        title = _extract_html_title(root)

    authors: list[str] = []
    authors_node = _find_first(root, lambda n: n.has_class("authors"))
    if authors_node:
        author_links = _find_all(authors_node, lambda n: n.tag == "a")
        if author_links:
            authors = [a.clean_text() for a in author_links if a.clean_text()]
        else:
            raw_authors = re.sub(r"^\s*Authors:\s*", "", authors_node.clean_text(), flags=re.IGNORECASE)
            authors = [a.strip() for a in raw_authors.split(",") if a.strip()]

    date = ""
    date_node = _find_first(root, lambda n: n.has_class("dateline") or n.has_class("submission-history"))
    if date_node:
        date = date_node.clean_text()

    parts: list[str] = []
    if title:
        parts.append(title)
    if authors:
        parts.append(f"Authors: {', '.join(authors)}")
    if date:
        parts.append(date)
    if abstract_node:
        abstract_text = re.sub(r"^\s*Abstract:\s*", "", abstract_node.clean_text(), flags=re.IGNORECASE).strip()
        if abstract_text:
            parts.append(f"Abstract: {abstract_text}")

    text = _normalize_text("\n\n".join(parts))
    return ExtractedContent(
        extractor_kind="arxiv",
        title=title,
        text=text,
        raw_chars=raw_chars,
        extracted_chars=len(text),
        nav_chrome_ratio=_compute_nav_chrome_ratio(len(text), raw_visible_chars),
        metadata={
            "authors": authors,
            "date": date,
            "topics": [],
            "headings": [title] if title else [],
        },
    )


def _extract_github(root: _Node, raw_chars: int, raw_visible_chars: int) -> ExtractedContent | None:
    readme_node = _find_first(root, lambda n: n.tag == "article" and n.has_class("markdown-body"))
    desc_node = _find_first(
        root,
        lambda n: (n.tag == "p" and n.has_class("f4"))
        or (n.tag == "meta" and n.attrs.get("name", "").lower() == "description"),
    )
    if not readme_node and not desc_node:
        return None

    title = _extract_html_title(root)
    description = ""
    if desc_node:
        description = (
            desc_node.attrs.get("content", "").strip()
            if desc_node.tag == "meta"
            else desc_node.clean_text()
        )

    topics: list[str] = []
    for tnode in _find_all(root, lambda n: n.has_class("topic-tag")):
        t = tnode.clean_text()
        if t and t not in topics:
            topics.append(t)

    headings = _extract_headings(readme_node) if readme_node else []
    parts: list[str] = []
    if title:
        parts.append(title)
    if description:
        parts.append(description)
    if topics:
        parts.append(f"Topics: {', '.join(topics)}")
    if readme_node:
        readme_text = readme_node.clean_text(skip_tags=_CHROME_TAGS)
        if readme_text:
            parts.append(readme_text)

    text = _normalize_text("\n\n".join(parts))
    return ExtractedContent(
        extractor_kind="github",
        title=title,
        text=text,
        raw_chars=raw_chars,
        extracted_chars=len(text),
        nav_chrome_ratio=_compute_nav_chrome_ratio(len(text), raw_visible_chars),
        metadata={
            "authors": [],
            "date": "",
            "topics": topics,
            "headings": headings,
        },
    )


def _extract_wikipedia(root: _Node, raw_chars: int, raw_visible_chars: int) -> ExtractedContent | None:
    content_node = _find_first(root, lambda n: n.get_id() == "mw-content-text")
    if not content_node:
        return None

    title_node = _find_first(root, lambda n: n.get_id() == "firstHeading" or n.tag == "h1")
    title = title_node.clean_text() if title_node else _extract_html_title(root)

    skip_classes = frozenset({
        "navbox", "reflist", "references", "mw-editsection",
        "toc", "sidebar", "infobox", "hatnote", "mw-jump-link",
    })
    skip_ids = frozenset({"toc", "References", "External_links", "See_also"})

    headings = _extract_headings(content_node)
    body = content_node.clean_text(
        skip_tags=_CHROME_TAGS,
        skip_ids=skip_ids,
        skip_classes=skip_classes,
    )
    parts: list[str] = []
    if title:
        parts.append(title)
    if body:
        parts.append(body)

    text = _normalize_text("\n\n".join(parts))
    return ExtractedContent(
        extractor_kind="wikipedia",
        title=title,
        text=text,
        raw_chars=raw_chars,
        extracted_chars=len(text),
        nav_chrome_ratio=_compute_nav_chrome_ratio(len(text), raw_visible_chars),
        metadata={
            "authors": [],
            "date": "",
            "topics": [],
            "headings": headings,
        },
    )


def _extract_article_main(root: _Node, raw_chars: int, raw_visible_chars: int) -> ExtractedContent | None:
    candidates = _find_all(root, lambda n: n.tag in ("article", "main"))
    if not candidates:
        return None

    best_node = max(candidates, key=lambda n: len(n.clean_text()))
    text = best_node.clean_text()
    if not text:
        return None

    title = _extract_html_title(root)
    headings = _extract_headings(best_node)
    return ExtractedContent(
        extractor_kind="article_main",
        title=title,
        text=text,
        raw_chars=raw_chars,
        extracted_chars=len(text),
        nav_chrome_ratio=_compute_nav_chrome_ratio(len(text), raw_visible_chars),
        metadata={
            "authors": [],
            "date": "",
            "topics": [],
            "headings": headings,
        },
    )


def _extract_density(root: _Node, raw_chars: int, raw_visible_chars: int) -> ExtractedContent:
    candidates = _find_all(
        root,
        lambda n: n.tag in ("div", "section", "td", "body", "document"),
    )
    best_node = root
    best_score = -1.0
    for node in candidates:
        if node.tag in _CHROME_TAGS:
            continue
        cleaned = node.clean_text()
        if len(cleaned) < 20:
            continue
        raw = node.raw_text()
        density = len(cleaned) / max(len(raw), 1)
        # Prefer substantial, high-prose-density blocks.
        score = len(cleaned) * density
        if score > best_score:
            best_score = score
            best_node = node

    text = best_node.clean_text()
    title = _extract_html_title(root)
    headings = _extract_headings(best_node)
    return ExtractedContent(
        extractor_kind="density",
        title=title,
        text=text,
        raw_chars=raw_chars,
        extracted_chars=len(text),
        nav_chrome_ratio=_compute_nav_chrome_ratio(len(text), raw_visible_chars),
        metadata={
            "authors": [],
            "date": "",
            "topics": [],
            "headings": headings,
        },
    )


def _extract_plain_text(raw: str) -> ExtractedContent:
    raw_chars = len(raw)
    lines = raw.splitlines()
    kept: list[str] = []
    headings: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            kept.append("")
            continue
        if any(pat.match(stripped) for pat in _NAV_LINE_PATTERNS):
            continue
        if stripped.startswith("#"):
            headings.append(stripped.lstrip("#").strip())
        kept.append(stripped)

    text = _normalize_text("\n".join(kept))
    title = headings[0] if headings else (text.splitlines()[0][:120] if text else "")
    return ExtractedContent(
        extractor_kind="plain_text",
        title=title,
        text=text,
        raw_chars=raw_chars,
        extracted_chars=len(text),
        nav_chrome_ratio=_compute_nav_chrome_ratio(len(text), raw_chars),
        metadata={
            "authors": [],
            "date": "",
            "topics": [],
            "headings": headings,
        },
    )


def extract_main_content(raw_html_or_text: str, *, url: str = "") -> ExtractedContent:
    """Extract main prose and metadata from HTML or plain text/markdown."""
    safe_source_uri = ""
    if url:
        try:
            safe_source_uri = normalize_source_uri(url)
        except ValueError:
            safe_source_uri = ""

    raw = raw_html_or_text or ""
    if not _HTML_TAG_RE.search(raw):
        res = _extract_plain_text(raw)
        res.citation_receipt = build_citation_receipt(res, source_uri=safe_source_uri)
        return res

    parser = _DOMBuilder()
    parser.feed(raw)
    parser.close()
    root = parser.root

    raw_chars = len(raw)
    raw_visible_chars = len(root.raw_text())

    res: ExtractedContent | None = None
    if _host_matches(url, "arxiv.org"):
        res = _extract_arxiv(root, raw_chars, raw_visible_chars)

    if res is None and _host_matches(url, "github.com"):
        res = _extract_github(root, raw_chars, raw_visible_chars)

    if res is None and _host_matches(url, "wikipedia.org"):
        res = _extract_wikipedia(root, raw_chars, raw_visible_chars)

    if res is None:
        res = _extract_article_main(root, raw_chars, raw_visible_chars)

    if res is None:
        res = _extract_density(root, raw_chars, raw_visible_chars)

    res.citation_receipt = build_citation_receipt(res, source_uri=safe_source_uri)
    return res


def truncate_at_sentence_boundary(text: str, max_chars: int) -> str:
    """Truncate ``text`` to at most ``max_chars`` characters on a sentence boundary."""
    cleaned = _normalize_text(text)
    if max_chars <= 0:
        return ""
    if len(cleaned) <= max_chars:
        return cleaned

    window = cleaned[:max_chars]
    last_end = -1
    for match in _SENTENCE_END_RE.finditer(window):
        last_end = match.start() + 1

    if last_end >= max(1, int(max_chars * 0.4)):
        return window[:last_end].rstrip()

    # Fallback: truncate on the last whitespace boundary.
    last_space = window.rfind(" ")
    if last_space >= max(1, int(max_chars * 0.5)):
        return window[:last_space].rstrip()

    return window.rstrip()


def allocate_dynamic_excerpts(
    sources: Sequence[Mapping[str, Any]],
    *,
    batch_char_budget: int = DEFAULT_JEV_BATCH_CHAR_BUDGET,
) -> list[str]:
    """Allocate a shared character budget across sources using water-filling.

    Short sources yield unused characters to richer siblings so the total
    budget is utilized without dropping any source.
    """
    from fractalpus.research import _research_decision

    with _research_decision(
        __name__, "pre_tool_use", "content_extractor.excerpt_budget_allocated",
        truncate_at_sentence_boundary,
    ) as delta:
        texts = [
            _normalize_text(str(s.get("full_text") or s.get("text") or s.get("excerpt") or ""))
            for s in sources
        ]
        lengths = [len(text) for text in texts]
        allocations = _allocate_characters(lengths, batch_char_budget)
        excerpts = [
            truncate_at_sentence_boundary(text, limit)
            for text, limit in zip(texts, allocations, strict=True)
        ]
        used = sum(map(len, excerpts))
        if 0 < used <= batch_char_budget:
            delta.update(before=sum(lengths), after=used, budget=batch_char_budget)
        return excerpts


def _allocate_characters(lengths: Sequence[int], batch_char_budget: int) -> list[int]:
    n = len(lengths)
    allocations = [0] * n
    remaining_budget = batch_char_budget
    active = list(range(n))

    while active and remaining_budget > 0:
        share = remaining_budget // len(active)
        if share == 0:
            for idx in active[:remaining_budget]:
                if allocations[idx] < lengths[idx]:
                    allocations[idx] += 1
                    remaining_budget -= 1
            break

        satisfied: list[int] = []
        still_active: list[int] = []
        for idx in active:
            need = lengths[idx] - allocations[idx]
            if need <= share:
                allocations[idx] += need
                remaining_budget -= need
                satisfied.append(idx)
            else:
                still_active.append(idx)

        if not satisfied:
            # All remaining active sources need more than `share`.
            for i, idx in enumerate(active):
                extra = 1 if i < (remaining_budget - share * len(active)) else 0
                allocations[idx] += share + extra
            remaining_budget = 0
            break

        active = still_active

    return allocations
