"""Fast URL router and hybrid relevance scorer for Ghost Hands Web RAG.

Pure Python 3.10+ standard library + existing sibling modules loaded via
``_sibling_loader`` with an ``importlib.util.spec_from_file_location`` fallback.
Zero ``sys.path`` mutations and zero bare ``from scripts`` imports.

Jev integration calls the hosted ``jev-1.16.0`` API when ``jev_live=True``;
offline/fallback scoring uses a ``$0`` local deterministic Okapi BM25 +
L2-normalized TF-IDF cosine hybrid scorer.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
import hashlib
from html.parser import HTMLParser
import importlib.util as _importlib_util
import inspect
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.parse import urlparse
import uuid

_SCRIPT_DIR = Path(__file__).resolve().parent


def _resolve_sibling_loader() -> Callable[..., Any]:
    """Resolve ``load_sibling_module`` without ``sys.path`` mutation."""
    existing = sys.modules.get("scripts._sibling_loader") or sys.modules.get("_sibling_loader")
    if existing is not None and callable(getattr(existing, "load_sibling_module", None)):
        return existing.load_sibling_module
    try:
        from _sibling_loader import load_sibling_module as _loader  # type: ignore[no-redef]

        return _loader
    except ImportError:
        loader_path = _SCRIPT_DIR / "_sibling_loader.py"
        spec = _importlib_util.spec_from_file_location("scripts._sibling_loader", loader_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Unable to load _sibling_loader from {loader_path}")
        mod = _importlib_util.module_from_spec(spec)
        sys.modules["scripts._sibling_loader"] = mod
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            sys.modules.pop("scripts._sibling_loader", None)
            raise
        return mod.load_sibling_module


_RAW_LOAD_SIBLING_MODULE = _resolve_sibling_loader()


def _load_sibling_module(module_name: str, *, cache_name: str | None = None) -> Any:
    """Load a sibling module from this script directory via ``_sibling_loader``."""
    return _RAW_LOAD_SIBLING_MODULE(
        module_name,
        base_dir=_SCRIPT_DIR,
        cache_name=cache_name,
    )


BLOCK_REASONS: frozenset[str] = frozenset(
    {
        "BLOCKED_SSRF",
        "BLOCKED_ROBOTS",
        "BLOCKED_BY_CAPTCHA",
        "AUTH_REQUIRED",
    }
)

def _resolve_jev_model_id() -> str:
    try:
        cfg_mod = _load_sibling_module("config_loader")
        slug = getattr(cfg_mod, "MODEL_SLUG_JEV_1_16_0", None)
        if isinstance(slug, str) and slug.strip():
            return slug.strip()
    except Exception:
        pass
    return "jev-1.16.0"


JEV_HOSTED_MODEL_ID = _resolve_jev_model_id()
SCORING_ENGINE_HOSTED_JEV = "hosted_jev_1.16.0"
SCORING_ENGINE_LOCAL_BM25 = "local_bm25_tfidf_fallback"
VALID_ROUTES: frozenset[str] = frozenset({"static_http", "live_cdp", "ghost_hands"})

_LEGACY_VALID_ROUTES: frozenset[str] = frozenset({"static_http", "live_cdp"})
_BATCH_SCOUT_MODES: frozenset[str] = frozenset({"auto", "live", "mock", "http", "ghost_hands"})
_HYBRID_SCORING_ENGINE = "hybrid_jev_and_local_bm25"

_JS_APP_HOSTS: tuple[str, ...] = (
    "figma.com",
    "notion.so",
    "linear.app",
    "x.com",
    "twitter.com",
    "youtube.com",
    "reddit.com",
    "discord.com",
    "vercel.app",
    "netlify.app",
)

_JS_APP_PATH_HINTS: tuple[str, ...] = (
    "/app",
    "/dashboard",
    "/studio",
)

_STATIC_HOSTS: tuple[str, ...] = (
    "docs.",
    "arxiv.org",
    "github.com",
    "raw.githubusercontent.com",
    "pypi.org",
    "wikipedia.org",
)

_STATIC_SUFFIXES: tuple[str, ...] = (
    ".html",
    ".htm",
    ".md",
    ".txt",
)

_DOCS_HOSTS: tuple[str, ...] = (
    "readthedocs.io",
    "developer.mozilla.org",
    "pypi.org",
    "doc.rust-lang.org",
    "pkg.go.dev",
)

_LAB_BLOG_HOSTS: tuple[str, ...] = (
    "openai.com",
    "alignment.openai.com",
    "anthropic.com",
    "deepmind.google",
    "research.google",
    "blog.google",
    "ai.meta.com",
    "engineering.fb.com",
    "blogs.nvidia.com",
    "developer.nvidia.com",
    "mistral.ai",
    "cohere.com",
    "research.microsoft.com",
    "distill.pub",
    "bair.berkeley.edu",
    "crfm.stanford.edu",
    "hai.stanford.edu",
    "lilianweng.github.io",
    "transformer-circuits.pub",
    "jalammar.github.io",
    "karpathy.github.io",
)

_GITHUB_RESERVED_PATHS: frozenset[str] = frozenset(
    {
        "about",
        "collections",
        "enterprise",
        "explore",
        "features",
        "login",
        "marketplace",
        "notifications",
        "orgs",
        "pricing",
        "search",
        "settings",
        "signup",
        "sponsors",
        "topics",
    }
)

_ARXIV_ID_RE = re.compile(
    r"^/(?:abs|pdf|html)/([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)?)/?$",
    re.IGNORECASE,
)

_SKIP_HTML_TAGS: frozenset[str] = frozenset({"script", "style", "noscript", "template"})
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
_WS_RE = re.compile(r"\s+")
_WORD_RE = re.compile(r"[a-z0-9]+")

_BOILERPLATE_TERMS: tuple[str, ...] = (
    "cookie policy",
    "accept cookies",
    "privacy policy",
    "terms of service",
    "all rights reserved",
    "subscribe to our newsletter",
    "sign in to continue",
    "log in",
    "navigation menu",
    "copyright",
    "skip to content",
)
_BENCHMARK_TERMS: tuple[str, ...] = (
    "benchmark",
    "latency",
    "throughput",
    "p95",
    "p99",
    "ops/sec",
    "tokens/sec",
    "accuracy",
    "f1",
    "speedup",
    "eval",
    "score",
    "ms",
    "req/s",
)
_RISK_TERMS: tuple[str, ...] = (
    "risk",
    "vulnerability",
    "cve",
    "deprecated",
    "deprecation",
    "breaking change",
    "security",
    "outage",
    "failure",
    "regression",
    "warning",
    "exploit",
    "limitation",
)
_PRIOR_ART_TERMS: tuple[str, ...] = (
    "prior art",
    "arxiv",
    "paper",
    "rfc",
    "github",
    "repository",
    "implementation",
    "framework",
    "library",
    "baseline",
    "related work",
    "precedent",
)


class _SafeHTMLTextExtractor(HTMLParser):
    """Strip markup and drop content inside script/style/noscript/template tags."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in _SKIP_HTML_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0:
            self._chunks.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in _SKIP_HTML_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
        elif self._skip_depth == 0:
            self._chunks.append(" ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skip_depth == 0 and tag.lower() not in _SKIP_HTML_TAGS:
            self._chunks.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self) -> str:
        joined = "".join(self._chunks)
        cleaned = _ZERO_WIDTH_RE.sub("", joined)
        return _WS_RE.sub(" ", cleaned).strip()


def _strip_html(raw: str) -> str:
    parser = _SafeHTMLTextExtractor()
    parser.feed(raw)
    parser.close()
    return parser.get_text()


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    """Return a deterministic SHA-256 hex digest for a JSON-serializable payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _host_matches(host: str, candidate: str) -> bool:
    if candidate.endswith("."):
        return host.startswith(candidate)
    return host == candidate or host.endswith(f".{candidate}")


def _extract_route_from_answer(answer: Any) -> str | None:
    """Extract a valid route string from a hosted Jev answer payload."""
    candidate: Any = None
    if isinstance(answer, str):
        candidate = answer.strip()
    elif isinstance(answer, Mapping):
        if "route" in answer:
            entry = answer["route"]
            if isinstance(entry, str):
                candidate = entry.strip()
            elif isinstance(entry, Mapping):
                for key in ("choice", "value", "selected", "answer"):
                    if key in entry and isinstance(entry[key], str):
                        candidate = entry[key].strip()
                        break
        elif "answers" in answer:
            answers = answer["answers"]
            if isinstance(answers, Mapping) and "route" in answers:
                return _extract_route_from_answer({"route": answers["route"]})
            if isinstance(answers, list):
                for item in answers:
                    if isinstance(item, Mapping) and item.get("id") == "route":
                        for key in ("choice", "value", "selected", "answer"):
                            if key in item and isinstance(item[key], str):
                                candidate = item[key].strip()
                                break
        else:
            for key in ("choice", "value", "selected", "answer"):
                if key in answer and isinstance(answer[key], str):
                    candidate = answer[key].strip()
                    break

    if isinstance(candidate, str) and candidate in _LEGACY_VALID_ROUTES:
        return candidate
    return None


def _heuristic_route(url: str) -> tuple[str, str]:
    """Deterministically route a URL using fast host, path, and suffix hints."""
    raw = str(url).strip()
    lower_raw = raw.lower()
    if "#/" in lower_raw:
        return ("live_cdp", "heuristic_js_app_hint")

    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()

    if any(_host_matches(host, h) for h in _JS_APP_HOSTS):
        return ("live_cdp", "heuristic_js_app_hint")

    if any(path == hint or path.startswith(f"{hint}/") for hint in _JS_APP_PATH_HINTS):
        return ("live_cdp", "heuristic_js_app_hint")

    if path.endswith(_STATIC_SUFFIXES):
        return ("static_http", "heuristic_static_default")

    if any(_host_matches(host, h) for h in _STATIC_HOSTS):
        return ("static_http", "heuristic_static_default")

    if path == "/docs" or path.startswith("/docs/"):
        return ("static_http", "heuristic_static_default")

    return ("static_http", "heuristic_static_default")


def _normalize_capsule(capsule: Any) -> dict[str, Any]:
    """Normalize a raw DOM capsule mapping or string into canonical fields."""
    if isinstance(capsule, str):
        text = _WS_RE.sub(" ", capsule).strip()
        return {
            "url": "",
            "title": "",
            "text": text,
            "raw_chars": len(capsule),
        }
    if isinstance(capsule, Mapping):
        url = str(capsule.get("url") or "").strip()
        title = str(capsule.get("title") or "").strip()
        raw_html = capsule.get("html")
        raw_text = capsule.get("text")
        raw_content = capsule.get("content")

        if isinstance(raw_html, str) and raw_html:
            raw_chars = len(raw_html)
            text = _strip_html(raw_html)
            if isinstance(raw_text, str) and raw_text.strip():
                text = _WS_RE.sub(" ", raw_text).strip()
        elif isinstance(raw_text, str):
            raw_chars = len(raw_text)
            text = _WS_RE.sub(" ", raw_text).strip()
        elif isinstance(raw_content, str):
            raw_chars = len(raw_content)
            text = (
                _strip_html(raw_content)
                if "<" in raw_content and ">" in raw_content
                else _WS_RE.sub(" ", raw_content).strip()
            )
        else:
            parts: list[str] = []
            for field in ("headings", "text_blocks", "code_blocks"):
                val = capsule.get(field)
                if isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
                    for item in val:
                        s = _WS_RE.sub(" ", str(item)).strip()
                        if s:
                            parts.append(s)
            if parts:
                text = " ".join(parts)
                raw_chars = len(text)
            else:
                raw_chars = 0
                text = ""

        return {
            "url": url,
            "title": title,
            "text": text,
            "raw_chars": raw_chars,
        }
    s = str(capsule)
    return {
        "url": "",
        "title": "",
        "text": _WS_RE.sub(" ", s).strip(),
        "raw_chars": len(s),
    }


def _make_snippet(text: str, query: str, max_chars: int = 240) -> str:
    """Extract a compact query-focused snippet from ``text``."""
    clean = _WS_RE.sub(" ", text).strip()
    if not clean:
        return ""
    if len(clean) <= max_chars:
        return clean
    lower_clean = clean.lower()
    best_pos = -1
    for tok in _WORD_RE.findall(query.lower()):
        if len(tok) < 3:
            continue
        pos = lower_clean.find(tok)
        if pos != -1:
            best_pos = pos
            break
    if best_pos == -1:
        return clean[: max_chars - 3].rstrip() + "..."
    start = max(0, best_pos - max_chars // 3)
    end = min(len(clean), start + max_chars)
    snippet = clean[start:end].strip()
    if start > 0:
        snippet = "..." + snippet
    if end < len(clean):
        snippet = snippet.rstrip() + "..."
    return snippet


def _classify_category_local(combined: str, query_coverage: float) -> tuple[str, int]:
    """Deterministically classify a normalized document into one of 5 categories."""
    if not combined:
        return "boilerplate", 0

    bp_hits = sum(1 for t in _BOILERPLATE_TERMS if t in combined)
    if bp_hits >= 1 and query_coverage < 0.5:
        return "boilerplate", bp_hits

    bm_hits = sum(1 for t in _BENCHMARK_TERMS if t in combined)
    rk_hits = sum(1 for t in _RISK_TERMS if t in combined)
    pa_hits = sum(1 for t in _PRIOR_ART_TERMS if t in combined)

    if bm_hits >= 2 or (bm_hits >= 1 and rk_hits == 0 and pa_hits == 0):
        return "benchmark", bm_hits
    if rk_hits >= 1 and rk_hits >= pa_hits:
        return "risk", rk_hits
    if pa_hits >= 1:
        return "prior_art", pa_hits
    return "relevant", 0


def should_escalate_to_cdp(fetch_result: Mapping[str, Any]) -> bool:
    """Return True only when a static fetch yielded an unblocked SPA shell.

    Blocked fetches (any truthy ``block_reason``, including ``BLOCK_REASONS``)
    must never escalate to live CDP.
    """
    if fetch_result.get("block_reason"):
        return False
    return bool(fetch_result.get("is_spa_shell"))


def classify_prior_art_source(url: str) -> dict[str, Any]:
    """Classify a prior-art source URL and extract a normalized citation ID.

    Returns a dictionary with keys ``url``, ``domain``, ``source_kind``,
    ``citation_id``, and ``default_route``.
    """
    url_str = str(url).strip()
    parsed = urlparse(url_str)
    domain = (parsed.hostname or "").lower()
    path = parsed.path or ""
    path_lower = path.lower()
    default_route, _ = _heuristic_route(url_str)

    if _host_matches(domain, "arxiv.org"):
        match = _ARXIV_ID_RE.match(path)
        if match:
            arxiv_id = match.group(1).rstrip("/")
            if arxiv_id.lower().endswith(".pdf"):
                arxiv_id = arxiv_id[:-4]
            citation_id = f"arXiv:{arxiv_id}"
        else:
            citation_id = f"{domain}{path.rstrip('/')}" if path else domain
        return {
            "url": url_str,
            "domain": domain,
            "source_kind": "arxiv",
            "citation_id": citation_id,
            "default_route": "static_http",
        }

    if _host_matches(domain, "github.com") or domain == "raw.githubusercontent.com":
        parts = [p for p in path.split("/") if p]
        if (
            domain == "raw.githubusercontent.com"
            and len(parts) >= 2
        ) or (
            len(parts) >= 2
            and parts[0].lower() not in _GITHUB_RESERVED_PATHS
        ):
            owner = parts[0]
            repo = parts[1][:-4] if parts[1].lower().endswith(".git") else parts[1]
            citation_id = f"{owner}/{repo}"
        else:
            citation_id = f"{domain}{path.rstrip('/')}" if path else domain
        return {
            "url": url_str,
            "domain": domain,
            "source_kind": "github",
            "citation_id": citation_id,
            "default_route": "static_http",
        }

    if (
        "#/" in url_str.lower()
        or any(_host_matches(domain, h) for h in _JS_APP_HOSTS)
        or any(path_lower == hint or path_lower.startswith(f"{hint}/") for hint in _JS_APP_PATH_HINTS)
    ):
        source_kind = "js_app"
        default_route = "live_cdp"
    elif (
        domain.startswith("docs.")
        or path_lower == "/docs"
        or path_lower.startswith("/docs/")
        or any(_host_matches(domain, h) for h in _DOCS_HOSTS)
    ):
        source_kind = "docs"
        default_route = "static_http"
    elif (
        domain.startswith("blog.")
        or domain.startswith("research.")
        or any(_host_matches(domain, h) for h in _LAB_BLOG_HOSTS)
        or (
            _host_matches(domain, "huggingface.co")
            and (path_lower == "/blog" or path_lower.startswith("/blog/"))
        )
        or (
            _host_matches(domain, "microsoft.com")
            and "/research/" in path_lower
        )
        or any(seg in path_lower for seg in ("/blog/", "/research/"))
    ):
        source_kind = "lab_blog"
    else:
        source_kind = "web"

    clean_path = path.rstrip("/")
    citation_id = f"{domain}{clean_path}" if domain else url_str
    return {
        "url": url_str,
        "domain": domain,
        "source_kind": source_kind,
        "citation_id": citation_id,
        "default_route": default_route,
    }


def _resolve_jev_live(
    jev_live: bool | None,
    *,
    fn_override: Callable[..., Any] | None = None,
) -> bool:
    """Resolve ``jev_live=None`` (``auto``) from explicit override or API credentials."""
    if jev_live is not None:
        return bool(jev_live)
    if fn_override is not None:
        return True
    return bool(os.environ.get("JEV_API_KEY") or os.environ.get("TYPESAFE_API_KEY"))


def route_url(
    url: str,
    *,
    query: str = "",
    scout_mode: str = "auto",
    jev_live: bool | None = None,
    parent_event_id: str | None = None,
    router_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Route a URL to either ``static_http`` or ``live_cdp``.

    Parameters
    ----------
    url:
        Target URL to route.
    query:
        Optional user/search query providing context for hosted ``jev-1.16.0`` routing.
    scout_mode:
        One of ``"auto"``, ``"live"``, or ``"mock"``.
    jev_live:
        When True in ``"auto"`` mode, invoke hosted ``jev-1.16.0`` System-1 routing
        and fail closed with ``RuntimeError`` on any error or non-``"ok"`` decision.
    parent_event_id:
        Optional parent telemetry event ID recorded in ``jev_receipt``.
    router_fn:
        Optional callable override ``router_fn(payload, questions)`` used instead
        of ``jev_adapter.ask_pack`` when ``jev_live=True``.

    Returns
    -------
    dict[str, Any]
        ``{"url": str, "route": "static_http" | "live_cdp", "reason": str, "jev_receipt": dict | None}``.
    """
    url_str = str(url)

    if scout_mode == "live":
        return {
            "url": url_str,
            "route": "live_cdp",
            "reason": "forced_live_mode",
            "jev_receipt": None,
        }

    if scout_mode == "mock":
        return {
            "url": url_str,
            "route": "static_http",
            "reason": "mock_mode",
            "jev_receipt": None,
        }

    if scout_mode != "auto":
        raise ValueError(f"Unsupported scout_mode: {scout_mode!r}")

    explicit_jev_live = jev_live is True
    effective_jev_live = _resolve_jev_live(jev_live, fn_override=router_fn)
    if effective_jev_live:
        jev_gates = _load_sibling_module("jev_gates")
        payload: dict[str, Any] = {"url": url_str, "query": str(query)}
        questions = [
            jev_gates.choice_question(
                "route",
                "Choose the best fetcher route for this URL and query.",
                {
                    "static_http": "Static HTML, docs, markdown, API text, or server-rendered pages.",
                    "live_cdp": "Client-rendered JS single-page apps, dynamic dashboards, or interactive web apps.",
                },
            )
        ]

        try:
            if router_fn is not None:
                decision = router_fn(payload, questions)
            else:
                jev_adapter = getattr(jev_gates, "jev_adapter", None)
                if jev_adapter is None:
                    jev_adapter = _load_sibling_module("jev_adapter")
                ask_pack = jev_adapter.ask_pack
                sig = inspect.signature(ask_pack)
                kwargs: dict[str, Any] = {}
                if "caller_scope" in sig.parameters:
                    kwargs["caller_scope"] = "ghost_hands.web_rag_router"
                if "parent_event_id" in sig.parameters:
                    kwargs["parent_event_id"] = parent_event_id
                decision = ask_pack(payload, questions, **kwargs)
        except Exception as exc:
            if explicit_jev_live:
                raise RuntimeError(f"Jev live router call failed for {url_str}: {exc}") from exc
            route, reason = _heuristic_route(url_str)
            return {
                "url": url_str,
                "route": route,
                "reason": reason,
                "jev_receipt": None,
            }

        if not (hasattr(decision, "status") and hasattr(decision, "answer")):
            if explicit_jev_live:
                raise RuntimeError("Jev live router returned invalid decision object (missing status/answer)")
            route, reason = _heuristic_route(url_str)
            return {"url": url_str, "route": route, "reason": reason, "jev_receipt": None}

        if getattr(decision, "status") != "ok":
            if explicit_jev_live:
                raise RuntimeError(f"Jev live router returned non-ok status: {getattr(decision, 'status')!r}")
            route, reason = _heuristic_route(url_str)
            return {"url": url_str, "route": route, "reason": reason, "jev_receipt": None}

        route = _extract_route_from_answer(getattr(decision, "answer"))
        if route not in _LEGACY_VALID_ROUTES:
            if explicit_jev_live:
                raise RuntimeError(f"Jev live router returned invalid route answer: {getattr(decision, 'answer')!r}")
            route, reason = _heuristic_route(url_str)
            return {"url": url_str, "route": route, "reason": reason, "jev_receipt": None}

        call_id = getattr(decision, "call_id", None) or str(uuid.uuid4())
        input_sha256 = getattr(decision, "input_sha256", None) or _canonical_sha256(payload)
        latency_ms = getattr(decision, "latency_ms", 0.0)
        cost_usd_est = getattr(decision, "cost_usd_est", 0.0)

        return {
            "url": url_str,
            "route": route,
            "reason": "jev_router",
            "jev_receipt": {
                "call_id": str(call_id),
                "modality": "text",
                "input_sha256": str(input_sha256),
                "latency_ms": float(latency_ms) if latency_ms is not None else 0.0,
                "cost_usd_est": float(cost_usd_est) if cost_usd_est is not None else 0.0,
                "parent_event_id": parent_event_id,
            },
        }

    route, reason = _heuristic_route(url_str)
    return {
        "url": url_str,
        "route": route,
        "reason": reason,
        "jev_receipt": None,
    }


def _route_single_for_batch(
    url_str: str,
    *,
    query: str,
    scout_mode: str,
    jev_live: bool | None,
    prefer_ghost_hands: bool,
    parent_event_id: str | None,
    router_fn: Callable[..., Any] | None,
) -> dict[str, Any]:
    meta = classify_prior_art_source(url_str)
    fallback_route: str | None = None

    if scout_mode == "http":
        decision = {
            "url": url_str,
            "route": "static_http",
            "reason": "forced_http_mode",
            "jev_receipt": None,
        }
    elif scout_mode == "ghost_hands":
        decision = {
            "url": url_str,
            "route": "ghost_hands",
            "reason": "forced_ghost_hands_mode",
            "jev_receipt": None,
        }
        fallback_route = "static_http"
    else:
        decision = route_url(
            url_str,
            query=query,
            scout_mode=scout_mode,
            jev_live=jev_live,
            parent_event_id=parent_event_id,
            router_fn=router_fn,
        )

    route = decision["route"]
    reason = decision["reason"]
    receipt = decision.get("jev_receipt")
    if isinstance(receipt, Mapping):
        receipt = dict(receipt)
        receipt["model"] = JEV_HOSTED_MODEL_ID

    if prefer_ghost_hands and route == "live_cdp":
        route = "ghost_hands"
        fallback_route = "static_http"
        reason = f"{reason}_promoted_ghost_hands"

    entry: dict[str, Any] = {
        "url": url_str,
        "route": route,
        "reason": reason,
        "fallback_route": fallback_route,
        "domain": meta["domain"],
        "source_kind": meta["source_kind"],
        "citation_id": meta["citation_id"],
        "jev_receipt": receipt,
    }
    return entry


def _resolve_dynamic_concurrency(
    requested: int | None,
    *,
    source_count: int | None = None,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
    mode: str = "http",
) -> dict[str, Any]:
    """Resolve effective concurrency via ``cul_research_scout`` or a pure-stdlib fallback."""
    if requested is not None:
        eff = max(1, int(requested))
        free_ram_mb: float | None = None
        if resource_probe is not None:
            try:
                probe = resource_probe()
                raw_free = probe.get("free_ram_mb") if isinstance(probe, Mapping) else None
                if raw_free is not None:
                    free_ram_mb = float(raw_free)
            except Exception:
                free_ram_mb = None
        return {
            "requested_concurrency": eff,
            "effective_concurrency": eff,
            "admission_mode": "explicit_verbatim",
            "host_free_ram_mb": free_ram_mb,
        }

    try:
        scout = _load_sibling_module("ghost_hands_research_scout")
        resolver = getattr(scout, "resolve_effective_concurrency", None)
        if callable(resolver):
            resolved = resolver(
                None,
                source_count=source_count,
                resource_probe=resource_probe,
                mode=mode,
            )
            if isinstance(resolved, Mapping):
                return {
                    "requested_concurrency": resolved.get("requested_concurrency"),
                    "effective_concurrency": max(1, int(resolved.get("effective_concurrency", 1))),
                    "admission_mode": str(resolved.get("admission_mode", "live_ram_adaptive")),
                    "host_free_ram_mb": resolved.get("host_free_ram_mb"),
                }
    except Exception:
        pass

    import os

    free_ram_mb = None
    total_ram_mb: float | None = None
    cpu_count = max(1, os.cpu_count() or 1)
    if resource_probe is not None:
        try:
            probe = resource_probe()
            if isinstance(probe, Mapping):
                if probe.get("free_ram_mb") is not None:
                    free_ram_mb = float(probe["free_ram_mb"])
                if probe.get("total_ram_mb") is not None:
                    total_ram_mb = float(probe["total_ram_mb"])
                if probe.get("cpu_count") is not None:
                    cpu_count = max(1, int(probe["cpu_count"]))
        except Exception:
            free_ram_mb = None

    if free_ram_mb is not None:
        ref_total = total_ram_mb if (total_ram_mb is not None and total_ram_mb > 0) else free_ram_mb
        abs_floor = min(2048.0, ref_total * 0.5)
        headroom_mb = max(abs_floor, ref_total * 0.15)
        usable_mb = max(0.0, free_ram_mb - headroom_mb)
        per_src_mb = 180.0 if mode in ("live", "cdp_live", "ghost_hands", "web_swarm") else 32.0
        ram_budget = max(1, int(usable_mb // per_src_mb))
        eff = (
            max(1, min(ram_budget, int(source_count)))
            if (source_count is not None and source_count > 0)
            else ram_budget
        )
        return {
            "requested_concurrency": None,
            "effective_concurrency": eff,
            "admission_mode": "live_ram_adaptive",
            "host_free_ram_mb": free_ram_mb,
        }

    cpu_budget = max(1, cpu_count * 4)
    eff = (
        max(1, min(cpu_budget, int(source_count)))
        if (source_count is not None and source_count > 0)
        else cpu_budget
    )
    return {
        "requested_concurrency": None,
        "effective_concurrency": eff,
        "admission_mode": "cpu_adaptive",
        "host_free_ram_mb": None,
    }


def route_urls_batch(
    urls: Sequence[str],
    *,
    query: str = "",
    scout_mode: str = "auto",
    jev_live: bool | None = None,
    prefer_ghost_hands: bool = False,
    max_concurrency: int | None = None,
    max_per_domain: int | None = 3,
    parent_event_id: str | None = None,
    router_fn: Callable[..., Any] | None = None,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Route a batch of URLs into ``static_http``, ``live_cdp``, and ``ghost_hands`` buckets.

    When ``jev_live=True`` in ``"auto"`` mode, invokes the hosted ``jev-1.16.0``
    router in parallel using either the caller's ``max_concurrency`` verbatim or
    live OS RAM/CPU-adaptive admission when ``max_concurrency=None``, and stamps
    each receipt with ``"model": JEV_HOSTED_MODEL_ID``.
    """
    if scout_mode not in _BATCH_SCOUT_MODES:
        raise ValueError(f"Unsupported scout_mode: {scout_mode!r}")

    effective_max_per_domain = None if max_per_domain is None else max(1, int(max_per_domain))

    unique_urls: list[str] = []
    seen: set[str] = set()
    for raw_url in urls:
        u = str(raw_url)
        if u not in seen:
            seen.add(u)
            unique_urls.append(u)

    admission = _resolve_dynamic_concurrency(
        max_concurrency,
        source_count=len(unique_urls) or None,
        resource_probe=resource_probe,
        mode="http",
    )
    effective_concurrency = admission["effective_concurrency"]
    admission_mode = admission["admission_mode"]
    host_free_ram_mb = admission["host_free_ram_mb"]
    requested_concurrency = admission["requested_concurrency"]

    t0 = time.perf_counter()
    effective_jev_live = _resolve_jev_live(jev_live, fn_override=router_fn)
    entries: list[dict[str, Any]]
    if effective_jev_live and scout_mode == "auto" and unique_urls:
        workers = min(effective_concurrency, len(unique_urls))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [
                executor.submit(
                    _route_single_for_batch,
                    u,
                    query=query,
                    scout_mode=scout_mode,
                    jev_live=jev_live,
                    prefer_ghost_hands=prefer_ghost_hands,
                    parent_event_id=parent_event_id,
                    router_fn=router_fn,
                )
                for u in unique_urls
            ]
            entries = [fut.result() for fut in futures]
    else:
        entries = [
            _route_single_for_batch(
                u,
                query=query,
                scout_mode=scout_mode,
                jev_live=jev_live,
                prefer_ghost_hands=prefer_ghost_hands,
                parent_event_id=parent_event_id,
                router_fn=router_fn,
            )
            for u in unique_urls
        ]

    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    routes: dict[str, dict[str, Any]] = {}
    buckets: dict[str, list[str]] = {
        "static_http": [],
        "live_cdp": [],
        "ghost_hands": [],
    }
    jev_receipts: list[dict[str, Any]] = []
    source_kind_counts: dict[str, int] = {}
    domain_counts: dict[str, int] = {}

    for entry in entries:
        u = entry["url"]
        routes[u] = entry
        buckets[entry["route"]].append(u)
        receipt = entry.get("jev_receipt")
        if receipt is not None:
            jev_receipts.append(receipt)
        kind = entry["source_kind"]
        source_kind_counts[kind] = source_kind_counts.get(kind, 0) + 1
        domain = entry["domain"] or "unknown"
        domain_counts[domain] = domain_counts.get(domain, 0) + 1

    route_counts = {name: len(items) for name, items in buckets.items()}
    return {
        "routes": routes,
        "buckets": buckets,
        "jev_receipts": jev_receipts,
        "telemetry": {
            "elapsed_ms": round(elapsed_ms, 3),
            "urls_routed": len(routes),
            "route_counts": route_counts,
            "source_kind_counts": source_kind_counts,
            "domain_counts": domain_counts,
            "max_concurrency_requested": requested_concurrency,
            "max_concurrency_effective": effective_concurrency,
            "effective_concurrency": effective_concurrency,
            "admission_mode": admission_mode,
            "host_free_ram_mb": host_free_ram_mb,
            "max_per_domain": effective_max_per_domain,
        },
    }


def compute_local_bm25_scores(
    capsules: Sequence[Mapping[str, Any]],
    query: str,
    *,
    k1: float = 1.5,
    b: float = 0.75,
) -> list[dict[str, Any]]:
    """Score capsules with a ``$0`` local deterministic Okapi BM25 + TF-IDF cosine scorer.

    Pure Python stdlib fallback used when hosted ``jev-1.16.0`` scoring is
    disabled or unavailable. Always emits ``cost_usd_est = 0.0`` and
    ``scoring_engine = SCORING_ENGINE_LOCAL_BM25``.
    """
    capsule_list = list(capsules)
    if not capsule_list:
        return []

    query_tokens = _WORD_RE.findall(str(query).lower())
    query_tf = Counter(query_tokens)
    unique_query_terms = set(query_tf.keys())

    normalized: list[dict[str, Any]] = []
    doc_tfs: list[Counter[str]] = []
    doc_lens: list[int] = []
    df: Counter[str] = Counter()

    for cap in capsule_list:
        norm = _normalize_capsule(cap)
        combined = f"{norm['title']} {norm['text']} {norm['url']}".lower().strip()
        tokens = _WORD_RE.findall(combined)
        tf = Counter(tokens)
        normalized.append({**norm, "combined": combined})
        doc_tfs.append(tf)
        doc_lens.append(len(tokens))
        for term in tf:
            df[term] += 1

    num_docs = len(capsule_list)
    avgdl = (sum(doc_lens) / num_docs) if num_docs > 0 else 0.0

    idf_bm25: dict[str, float] = {}
    idf_tfidf: dict[str, float] = {}
    for term in unique_query_terms:
        n_q = df.get(term, 0)
        idf_bm25[term] = math.log(1.0 + (num_docs - n_q + 0.5) / (n_q + 0.5))
        idf_tfidf[term] = math.log((1.0 + num_docs) / (1.0 + n_q)) + 1.0

    query_vec: dict[str, float] = {
        term: (1.0 + math.log(count)) * idf_tfidf[term]
        for term, count in query_tf.items()
    }
    query_norm = math.sqrt(sum(w * w for w in query_vec.values()))

    bm25_raws: list[float] = []
    tfidf_cosines: list[float] = []
    matched_list: list[list[str]] = []

    for tf, dl in zip(doc_tfs, doc_lens):
        bm25_val = 0.0
        matched: list[str] = []
        if avgdl > 0.0 and unique_query_terms:
            for term in unique_query_terms:
                f = tf.get(term, 0)
                if f <= 0:
                    continue
                matched.append(term)
                denom = f + k1 * (1.0 - b + b * (dl / avgdl))
                bm25_val += idf_bm25[term] * ((f * (k1 + 1.0)) / denom)
        bm25_raws.append(bm25_val)
        matched_list.append(sorted(matched))

        if query_norm > 0.0 and tf:
            doc_norm_sq = 0.0
            dot = 0.0
            for term, count in tf.items():
                doc_idf = idf_tfidf.get(term)
                if doc_idf is None:
                    doc_idf = math.log((1.0 + num_docs) / (1.0 + df.get(term, 0))) + 1.0
                w_doc = (1.0 + math.log(count)) * doc_idf
                doc_norm_sq += w_doc * w_doc
                w_q = query_vec.get(term)
                if w_q is not None:
                    dot += w_doc * w_q
            doc_norm = math.sqrt(doc_norm_sq)
            cosine = (dot / (doc_norm * query_norm)) if doc_norm > 0.0 else 0.0
        else:
            cosine = 0.0
        tfidf_cosines.append(max(0.0, min(1.0, cosine)))

    max_bm25 = max(bm25_raws) if bm25_raws else 0.0

    results: list[dict[str, Any]] = []
    for norm, bm25_raw, tfidf_cos, matched_terms in zip(
        normalized, bm25_raws, tfidf_cosines, matched_list
    ):
        snippet = _make_snippet(norm["text"], query)
        coverage = (len(matched_terms) / len(unique_query_terms)) if unique_query_terms else 0.3
        category, hit_count = _classify_category_local(norm["combined"], coverage)

        if category == "boilerplate":
            score = round(min(0.15, 0.05 + 0.02 * hit_count), 4) if norm["combined"] else 0.0
        elif not unique_query_terms:
            score = 0.35 if norm["text"] else 0.0
        elif bm25_raw == 0.0 and tfidf_cos == 0.0:
            score = 0.0
        else:
            bm25_norm = (bm25_raw / max_bm25) if max_bm25 > 0.0 else 0.0
            bm25_sat = bm25_raw / (bm25_raw + 1.5)
            bm25_blend = 0.5 * bm25_norm + 0.5 * bm25_sat
            score = round(
                max(0.0, min(1.0, 0.45 * bm25_blend + 0.35 * tfidf_cos + 0.20 * coverage)),
                4,
            )

        results.append(
            {
                "url": norm["url"],
                "title": norm["title"],
                "category": category,
                "score": score,
                "bm25_raw": round(bm25_raw, 4),
                "tfidf_cosine": round(tfidf_cos, 4),
                "matched_terms": matched_terms,
                "snippet": snippet,
                "raw_chars": norm["raw_chars"],
                "capsule_chars": len(snippet),
                "scoring_engine": SCORING_ENGINE_LOCAL_BM25,
                "jev_mode": "fallback",
                "cost_usd_est": 0.0,
                "jev_receipt": None,
            }
        )

    return results


def _score_one_with_jev(
    cul_jev_parser: Any,
    capsule: Mapping[str, Any],
    query: str,
    *,
    jev_fn: Callable[..., Any] | None,
    parent_event_id: str | None,
) -> tuple[dict[str, Any], float]:
    t0 = time.perf_counter()
    res = cul_jev_parser.classify_capsule(
        capsule,
        query,
        live=True,
        jev_fn=jev_fn,
        parent_event_id=parent_event_id,
    )
    duration_ms = (time.perf_counter() - t0) * 1000.0
    return res, duration_ms


def score_capsules_with_jev_or_bm25(
    capsules: Sequence[Mapping[str, Any]],
    query: str,
    *,
    jev_live: bool | None = None,
    fail_closed_on_jev_error: bool = False,
    min_score: float = 0.25,
    jev_fn: Callable[..., Any] | None = None,
    parent_event_id: str | None = None,
    max_workers: int | None = None,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Score capsules via hosted ``jev-1.16.0`` in parallel or ``$0`` local BM25/TF-IDF fallback.

    When ``jev_live=True``, fans out ``cul_jev_parser.classify_capsule(..., live=True)``
    across worker threads using either ``max_workers`` verbatim (capped only by
    ``len(capsules)``) or live OS RAM/CPU-adaptive admission when
    ``max_workers=None``, and attaches ``"model": JEV_HOSTED_MODEL_ID`` to every
    receipt. On error, raises ``RuntimeError`` if
    ``fail_closed_on_jev_error=True``, else degrades gracefully to
    ``compute_local_bm25_scores`` with an honest ``jev_mode`` (``"partial"`` or
    ``"fallback"``) and ``fallback_reason``.
    """
    capsule_list = list(capsules)
    total_capsules = len(capsule_list)
    t_start = time.perf_counter()

    admission = _resolve_dynamic_concurrency(
        max_workers,
        source_count=total_capsules or None,
        resource_probe=resource_probe,
        mode="http",
    )
    requested_workers = admission["requested_concurrency"]
    effective_workers = admission["effective_concurrency"]
    admission_mode = admission["admission_mode"]
    host_free_ram_mb = admission["host_free_ram_mb"]

    jev_receipts: list[dict[str, Any]] = []
    scored_items: list[dict[str, Any]] = []
    live_count = 0
    fallback_count = 0
    any_cache_hit = False
    fallback_reasons: list[str] = []
    estimated_serial_ms = 0.0
    total_cost_usd_est = 0.0
    workers_used = 1

    if total_capsules == 0:
        scoring_elapsed_ms = (time.perf_counter() - t_start) * 1000.0
        return {
            "query": query,
            "jev_mode": "fallback",
            "jev_model": JEV_HOSTED_MODEL_ID,
            "scoring_engine": SCORING_ENGINE_LOCAL_BM25,
            "fallback_reason": None,
            "cache_hit": False,
            "raw_chars": 0,
            "capsule_chars": 0,
            "reduction_pct": 0.0,
            "total_capsules": 0,
            "kept_count": 0,
            "filtered_count": 0,
            "evidence": [],
            "jev_receipts": [],
            "jev_receipt_count": 0,
            "telemetry": {
                "scoring_elapsed_ms": round(scoring_elapsed_ms, 3),
                "estimated_serial_ms": 0.0,
                "scoring_speedup_x": 1.0,
                "workers_used": 0,
                "total_cost_usd_est": 0.0,
                "admission_mode": admission_mode,
                "host_free_ram_mb": host_free_ram_mb,
                "max_workers_requested": requested_workers,
                "max_workers_effective": effective_workers,
            },
        }

    if _resolve_jev_live(jev_live, fn_override=jev_fn):
        bm25_cache: list[dict[str, Any]] | None = None
        workers_used = min(effective_workers, max(1, total_capsules))
        try:
            cul_jev_parser = _load_sibling_module("cul_jev_parser")
        except Exception as exc:
            if fail_closed_on_jev_error:
                raise RuntimeError(
                    f"Hosted {JEV_HOSTED_MODEL_ID} scoring failed: unable to load cul_jev_parser: {exc}"
                ) from exc
            fallback_reasons.append(f"cul_jev_parser_load_error: {exc}")
            bm25_cache = compute_local_bm25_scores(capsule_list, query)
            scored_items = bm25_cache
            fallback_count = total_capsules
            estimated_serial_ms = (time.perf_counter() - t_start) * 1000.0
        else:
            raw_outcomes: list[tuple[dict[str, Any] | None, float, Exception | None]] = []
            with ThreadPoolExecutor(max_workers=workers_used) as executor:
                futures = [
                    executor.submit(
                        _score_one_with_jev,
                        cul_jev_parser,
                        cap,
                        query,
                        jev_fn=jev_fn,
                        parent_event_id=parent_event_id,
                    )
                    for cap in capsule_list
                ]
                for fut in futures:
                    try:
                        res, dur_ms = fut.result()
                        raw_outcomes.append((res, dur_ms, None))
                    except Exception as exc:
                        if fail_closed_on_jev_error:
                            raise RuntimeError(
                                f"Hosted {JEV_HOSTED_MODEL_ID} scoring failed: {exc}"
                            ) from exc
                        raw_outcomes.append((None, 0.0, exc))

            for idx, (res, dur_ms, err) in enumerate(raw_outcomes):
                estimated_serial_ms += dur_ms
                if err is not None or res is None:
                    if bm25_cache is None:
                        bm25_cache = compute_local_bm25_scores(capsule_list, query)
                    fallback_reasons.append(str(err) if err is not None else "empty_jev_result")
                    scored_items.append(bm25_cache[idx])
                    fallback_count += 1
                    continue

                raw_receipt = res.get("jev_receipt")
                receipt: dict[str, Any] | None = None
                item_cost = 0.0
                if isinstance(raw_receipt, Mapping):
                    receipt = dict(raw_receipt)
                    receipt["model"] = JEV_HOSTED_MODEL_ID
                    item_cost = float(receipt.get("cost_usd_est") or 0.0)
                    jev_receipts.append(receipt)
                total_cost_usd_est += item_cost

                item_cache_hit = bool(res.get("cache_hit", False))
                if item_cache_hit:
                    any_cache_hit = True

                scored_items.append(
                    {
                        "url": str(res.get("url", "")),
                        "title": str(res.get("title", "")),
                        "category": str(res.get("category", "relevant")),
                        "score": float(res.get("score", 0.0)),
                        "snippet": str(res.get("snippet", "")),
                        "raw_chars": int(res.get("raw_chars", 0)),
                        "capsule_chars": int(res.get("capsule_chars", 0)),
                        "scoring_engine": SCORING_ENGINE_HOSTED_JEV,
                        "jev_mode": "live",
                        "cache_hit": item_cache_hit,
                        "cost_usd_est": item_cost,
                        "jev_receipt": receipt,
                    }
                )
                live_count += 1
    else:
        scored_items = compute_local_bm25_scores(capsule_list, query)
        fallback_count = total_capsules
        estimated_serial_ms = (time.perf_counter() - t_start) * 1000.0

    scoring_elapsed_ms = (time.perf_counter() - t_start) * 1000.0
    if estimated_serial_ms <= 0.0:
        estimated_serial_ms = scoring_elapsed_ms
    scoring_speedup_x = (
        round(estimated_serial_ms / scoring_elapsed_ms, 2)
        if scoring_elapsed_ms > 0.0
        else 1.0
    )

    if live_count == total_capsules:
        batch_jev_mode = "live"
        scoring_engine = SCORING_ENGINE_HOSTED_JEV
    elif live_count > 0 and fallback_count > 0:
        batch_jev_mode = "partial"
        scoring_engine = _HYBRID_SCORING_ENGINE
    else:
        batch_jev_mode = "fallback"
        scoring_engine = SCORING_ENGINE_LOCAL_BM25

    raw_chars = 0
    indexed_kept: list[tuple[float, int, dict[str, Any]]] = []
    for idx, item in enumerate(scored_items):
        raw_chars += int(item.get("raw_chars", 0))
        if item.get("category") == "boilerplate" or float(item.get("score", 0.0)) < min_score:
            continue
        indexed_kept.append((-float(item.get("score", 0.0)), idx, item))

    indexed_kept.sort(key=lambda pair: (pair[0], pair[1]))
    evidence = [item for _, _, item in indexed_kept]
    capsule_chars = sum(int(item.get("capsule_chars", 0)) for item in evidence)
    reduction_pct = (
        0.0
        if raw_chars == 0
        else round(max(0.0, min(100.0, (1.0 - capsule_chars / raw_chars) * 100.0)), 2)
    )
    kept_count = len(evidence)
    fallback_reason: str | None = None
    if fallback_reasons:
        fallback_reason = fallback_reasons[0]

    return {
        "query": query,
        "jev_mode": batch_jev_mode,
        "jev_model": JEV_HOSTED_MODEL_ID,
        "scoring_engine": scoring_engine,
        "fallback_reason": fallback_reason,
        "cache_hit": any_cache_hit,
        "raw_chars": raw_chars,
        "capsule_chars": capsule_chars,
        "reduction_pct": reduction_pct,
        "total_capsules": total_capsules,
        "kept_count": kept_count,
        "filtered_count": total_capsules - kept_count,
        "evidence": evidence,
        "jev_receipts": jev_receipts,
        "jev_receipt_count": len(jev_receipts),
        "telemetry": {
            "scoring_elapsed_ms": round(scoring_elapsed_ms, 3),
            "estimated_serial_ms": round(estimated_serial_ms, 3),
            "scoring_speedup_x": scoring_speedup_x,
            "workers_used": workers_used,
            "total_cost_usd_est": round(total_cost_usd_est, 8),
            "admission_mode": admission_mode,
            "host_free_ram_mb": host_free_ram_mb,
            "max_workers_requested": requested_workers,
            "max_workers_effective": effective_workers,
        },
    }


__all__ = [
    "BLOCK_REASONS",
    "JEV_HOSTED_MODEL_ID",
    "SCORING_ENGINE_HOSTED_JEV",
    "SCORING_ENGINE_LOCAL_BM25",
    "VALID_ROUTES",
    "classify_prior_art_source",
    "compute_local_bm25_scores",
    "route_url",
    "route_urls_batch",
    "score_capsules_with_jev_or_bm25",
    "should_escalate_to_cdp",
]
