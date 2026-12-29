#!/usr/bin/env python3
"""Single-command web RAG pipeline and hyper-parallel SOTA Prior-Art Research Engine.

Pipeline: ``url_guard -> cache -> router -> scout/http/ghost_hands -> dedup -> jev/bm25 -> dossier``.

Zero ``sys.path`` mutations; loads sibling modules via ``_sibling_loader``.
Defaults to deterministic offline/mock mode so it runs without a browser or
network connection and emits a compact ``/research-plan``-ready Markdown
evidence capsule with ``[UNTRUSTED_WEB_CONTENT]`` fences.

Scoring uses the hosted ``jev-1.16.0`` API when ``jev_live=True`` with a ``$0``
local deterministic BM25/TF-IDF fallback when offline or degraded.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import hashlib
import importlib.util
import inspect
import json
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

try:
    from scripts._sibling_loader import load_sibling_module
except ImportError:
    try:
        from _sibling_loader import load_sibling_module  # type: ignore[no-redef]
    except ImportError:
        _loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
        _loader_spec = importlib.util.spec_from_file_location("_sibling_loader", _loader_path)
        if _loader_spec is None or _loader_spec.loader is None:
            raise ImportError(f"Could not load _sibling_loader from {_loader_path}")
        _loader_mod = importlib.util.module_from_spec(_loader_spec)
        _loader_spec.loader.exec_module(_loader_mod)
        load_sibling_module = _loader_mod.load_sibling_module

_SCRIPTS_DIR = Path(__file__).resolve().parent
_scout = load_sibling_module("ghost_hands_research_scout", base_dir=_SCRIPTS_DIR)
_jev = load_sibling_module("cul_jev_parser", base_dir=_SCRIPTS_DIR)

def _resolve_jev_model_id() -> str:
    try:
        cfg_mod = load_sibling_module("config_loader", base_dir=_SCRIPTS_DIR)
        slug = getattr(cfg_mod, "MODEL_SLUG_JEV_1_16_0", None)
        if isinstance(slug, str) and slug.strip():
            return slug.strip()
    except Exception:
        pass
    return "jev-1.16.0"


JEV_HOSTED_MODEL_ID = _resolve_jev_model_id()
UNTRUSTED_WEB_CONTENT_START = "[UNTRUSTED_WEB_CONTENT]"
UNTRUSTED_WEB_CONTENT_END = "[/UNTRUSTED_WEB_CONTENT]"

_DEFAULT_MAX_TOTAL_CHARS = 16_000
_DEFAULT_CACHE_TTL_S = 3600.0
_MOCK_SYNTHETIC_IP = "93.184.216.34"
_HYPER_PARALLEL_DEFAULT_SOURCES: int | None = None
_HYPER_PARALLEL_HARD_CAP: int | None = None
_HANDOFF_BLOCK_REASONS = frozenset({"BLOCKED_BY_CAPTCHA", "AUTH_REQUIRED"})
_HARD_BLOCK_REASONS = frozenset({"BLOCKED_SSRF", "BLOCKED_ROBOTS"})
_TRACKING_QUERY_PARAMS = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "utm_id",
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
        "ref",
        "ref_src",
        "si",
    }
)
_PRIOR_ART_PYRAMID_TIERS = (
    "primary_papers",
    "reference_implementations",
    "lab_blogs_and_docs",
    "community_and_web",
)
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
_UNTRUSTED_OPEN_RE = re.compile(r"\[UNTRUSTED_WEB_CONTENT\]", re.IGNORECASE)
_UNTRUSTED_CLOSE_RE = re.compile(r"\[/UNTRUSTED_WEB_CONTENT\]", re.IGNORECASE)
_ARXIV_ID_RE = re.compile(r"/(?:abs|pdf)/([0-9]{4}\.[0-9]{4,5}(?:v[0-9]+)?|[a-z\-]+/[0-9]{7})", re.IGNORECASE)


def _get_url_guard() -> Any:
    return load_sibling_module("cul_url_guard", base_dir=_SCRIPTS_DIR)


def _get_http_fetcher() -> Any:
    return load_sibling_module("cul_http_fetcher", base_dir=_SCRIPTS_DIR)


def _get_scout_cache() -> Any:
    return load_sibling_module("cul_scout_cache", base_dir=_SCRIPTS_DIR)


def _get_router() -> Any:
    return load_sibling_module("cul_web_rag_router", base_dir=_SCRIPTS_DIR)


def _get_r7_reports() -> Any:
    return load_sibling_module("cul_r7_reports", base_dir=_SCRIPTS_DIR)


def _synthetic_mock_resolver(_hostname: str) -> list[str]:
    """Resolve synthetic offline hostnames to a safe public IP literal."""
    return [_MOCK_SYNTHETIC_IP]


def _synthetic_mock_robots_fetcher(_url: str) -> tuple[int, str]:
    """Allow-all robots fetcher used only in offline mock mode."""
    return (200, "User-agent: *\nAllow: /\n")


def _guard_target_url_offline_safe(
    url: str,
    *,
    scout_mode: str,
    strict_robots: bool,
    allow_private: bool,
    guard_resolver: Callable[..., Any] | None,
    guard_robots: Callable[..., Any] | None,
    url_guard: Any,
) -> Any:
    """Validate URL with SSRF+robots checks while forwarding resolver in offline/mock runs.

    ``cul_url_guard.check_robots()`` calls ``validate_url(robots_url)`` without
    forwarding ``resolver``, so synthetic hostnames fail with
    ``dns_resolution_failed`` under ``strict_robots=True`` if routed directly
    through ``url_guard.guard_url()``.
    """
    is_mock = scout_mode == "mock"
    if is_mock or guard_resolver is not None:
        scout_guard = getattr(_scout, "_guard_target_url", None)
        if callable(scout_guard):
            return scout_guard(
                url,
                is_mock=is_mock,
                strict_robots=strict_robots,
                allow_private=allow_private,
                resolver=guard_resolver,
                robots_fetcher=guard_robots,
            )

        ssrf_res = url_guard.validate_url(
            url,
            allow_private=allow_private,
            resolver=guard_resolver,
        )
        if not ssrf_res.allowed:
            return ssrf_res
        if strict_robots and guard_robots is not None:
            parts = urlsplit(ssrf_res.normalized_url)
            robots_url = f"{parts.scheme.lower()}://{parts.netloc.lower()}/robots.txt"
            try:
                status, body = guard_robots(robots_url)
            except Exception:
                return url_guard.UrlCheckResult(
                    allowed=False,
                    url=url,
                    normalized_url=ssrf_res.normalized_url,
                    reason=url_guard.BLOCKED_ROBOTS,
                    detail="robots_fetch_failed",
                    resolved_ips=ssrf_res.resolved_ips,
                )
            if status in (404, 410):
                return ssrf_res
            if 200 <= status < 300:
                rp = RobotFileParser()
                rp.parse((body or "").splitlines())
                if rp.can_fetch("FractalpusScout/3.0", ssrf_res.normalized_url):
                    return ssrf_res
                return url_guard.UrlCheckResult(
                    allowed=False,
                    url=url,
                    normalized_url=ssrf_res.normalized_url,
                    reason=url_guard.BLOCKED_ROBOTS,
                    detail="robots_disallowed",
                    resolved_ips=ssrf_res.resolved_ips,
                )
            return url_guard.UrlCheckResult(
                allowed=False,
                url=url,
                normalized_url=ssrf_res.normalized_url,
                reason=url_guard.BLOCKED_ROBOTS,
                detail="robots_fetch_failed",
                resolved_ips=ssrf_res.resolved_ips,
            )
        if strict_robots:
            return url_guard.guard_url(
                url,
                strict_robots=strict_robots,
                allow_private=allow_private,
                resolver=guard_resolver,
                robots_fetcher=None,
            )
        return ssrf_res

    return url_guard.guard_url(
        url,
        strict_robots=strict_robots,
        allow_private=allow_private,
        resolver=guard_resolver,
        robots_fetcher=guard_robots,
    )


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _neutralize_untrusted_fences(text: str) -> str:
    """Escape embedded ``[UNTRUSTED_WEB_CONTENT]`` tags case-insensitively."""
    escaped = _UNTRUSTED_OPEN_RE.sub("[UNTRUSTED_WEB_CONTENT_ESCAPED]", str(text))
    return _UNTRUSTED_CLOSE_RE.sub("[/UNTRUSTED_WEB_CONTENT_ESCAPED]", escaped)


def _fence_untrusted_text(text: str, *, url: str = "", title: str = "") -> str:
    """Wrap untrusted web text inside ``[UNTRUSTED_WEB_CONTENT]`` fences safely."""
    scout_fence = getattr(_scout, "fence_untrusted_web_content", None)
    if callable(scout_fence):
        return str(_call_with_supported_kwargs(scout_fence, text, url=url, title=title))
    cleaned = _neutralize_untrusted_fences(text)
    return f"{UNTRUSTED_WEB_CONTENT_START}\n{cleaned}\n{UNTRUSTED_WEB_CONTENT_END}"


def _canonicalize_url_fallback(url: str, *, strip_tracking_params: bool = True) -> str:
    trimmed = str(url).strip()
    try:
        parts = urlsplit(trimmed)
    except ValueError:
        return trimmed
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{host}:{port}"
    else:
        netloc = host or parts.netloc.lower()
    path = parts.path
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    query_pairs = parse_qsl(parts.query, keep_blank_values=True)
    if strip_tracking_params:
        query_pairs = [(k, v) for (k, v) in query_pairs if k.lower() not in _TRACKING_QUERY_PARAMS]
    query_pairs.sort()
    query = urlencode(query_pairs, doseq=True)
    return urlunsplit((scheme, netloc, path, query, ""))


def _canonicalize_url_safe(url: str, scout_cache: Any | None = None) -> str:
    fn = getattr(scout_cache, "canonicalize_url", None) if scout_cache is not None else None
    if callable(fn):
        return str(_call_with_supported_kwargs(fn, url, strip_tracking_params=True))
    return _canonicalize_url_fallback(url, strip_tracking_params=True)


def _canonical_capsule_text(capsule: Mapping[str, Any]) -> str:
    if isinstance(capsule.get("html"), str) and capsule["html"]:
        return capsule["html"]
    if isinstance(capsule.get("text"), str) and capsule["text"]:
        return capsule["text"]
    if isinstance(capsule.get("content"), str) and capsule["content"]:
        return capsule["content"]

    parts: list[str] = []
    for key in ("headings", "text_blocks", "code_blocks"):
        items = capsule.get(key)
        if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
            for item in items:
                cleaned = str(item).strip()
                if cleaned:
                    parts.append(cleaned)
    return " ".join(parts)


def _compute_content_hash_fallback(payload: Mapping[str, Any] | str) -> str:
    if isinstance(payload, str):
        raw_text = payload
    else:
        parts: list[str] = []
        title = str(payload.get("title") or "").strip()
        if title:
            parts.append(title)
        body = _canonical_capsule_text(payload)
        if body:
            parts.append(body)
        raw_text = " ".join(parts)
    normalized = _ZERO_WIDTH_RE.sub("", raw_text)
    normalized = re.sub(r"\s+", " ", normalized).strip().lower()
    return _sha256_text(normalized)


def _compute_content_hash_safe(payload: Mapping[str, Any] | str, scout_cache: Any | None = None) -> str:
    fn = getattr(scout_cache, "compute_content_hash", None) if scout_cache is not None else None
    if callable(fn):
        return str(fn(payload))
    return _compute_content_hash_fallback(payload)


def _classify_source_safe(url: str, router: Any | None = None) -> dict[str, Any]:
    fn = getattr(router, "classify_prior_art_source", None) if router is not None else None
    if callable(fn):
        classified = fn(url)
        if isinstance(classified, Mapping):
            return dict(classified)
    parsed = urlsplit(str(url).strip())
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if "arxiv.org" in host:
        match = _ARXIV_ID_RE.search(path)
        citation_id = f"arXiv:{match.group(1).removesuffix('.pdf')}" if match else host
        return {
            "url": url,
            "domain": host,
            "source_kind": "arxiv",
            "citation_id": citation_id,
            "default_route": "static_http",
        }
    if host == "github.com" or host.endswith(".github.com"):
        segments = [s for s in path.split("/") if s]
        citation_id = f"{segments[0]}/{segments[1]}" if len(segments) >= 2 else host
        return {
            "url": url,
            "domain": host,
            "source_kind": "github",
            "citation_id": citation_id,
            "default_route": "static_http",
        }
    if host.startswith("docs.") or "/docs/" in path.lower() or "pypi.org" in host or "readthedocs" in host:
        return {
            "url": url,
            "domain": host,
            "source_kind": "docs",
            "citation_id": host,
            "default_route": "static_http",
        }
    if any(k in host for k in ("openai.com", "deepmind.google", "anthropic.com", "ai.meta.com", "huggingface.co")):
        return {
            "url": url,
            "domain": host,
            "source_kind": "lab_blog",
            "citation_id": host,
            "default_route": "static_http",
        }
    return {
        "url": url,
        "domain": host,
        "source_kind": "web",
        "citation_id": host or str(url),
        "default_route": "static_http",
    }


def _safe_http_url(raw_url: str | None) -> str | None:
    if not raw_url:
        return None
    candidate = str(raw_url).strip()
    if not candidate:
        return None
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return candidate


def _extract_url_meta(capsule: Mapping[str, Any]) -> dict[str, Any]:
    url = str(capsule.get("url") or "").strip()
    canonical = _canonical_capsule_text(capsule)
    raw_sha = capsule.get("content_sha256")
    content_sha256 = str(raw_sha).strip() if isinstance(raw_sha, str) and raw_sha.strip() else _sha256_text(canonical)
    raw_bytes = capsule.get("byte_count")
    byte_count = int(raw_bytes) if isinstance(raw_bytes, (int, float)) else len(canonical.encode("utf-8"))
    return {
        "url": url,
        "final_url": str(capsule.get("final_url") or url),
        "content_sha256": content_sha256,
        "http_status": capsule.get("http_status"),
        "byte_count": byte_count,
        "block_reason": capsule.get("block_reason"),
        "source_kind": capsule.get("source_kind"),
    }


def _adapt_scout_capsule(capsule: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a ``cul_research_scout`` or ``cul_http_fetcher`` capsule into ``cul_jev_parser`` input."""
    url = str(capsule.get("url") or "").strip()
    title = str(capsule.get("title") or "").strip()

    if isinstance(capsule.get("html"), str) and capsule["html"]:
        return {"url": url, "title": title, "html": capsule["html"]}
    if isinstance(capsule.get("text"), str) and capsule["text"]:
        return {"url": url, "title": title, "text": capsule["text"]}
    if isinstance(capsule.get("content"), str) and capsule["content"]:
        return {"url": url, "title": title, "content": capsule["content"]}

    return {"url": url, "title": title, "text": _canonical_capsule_text(capsule)}


def _call_with_supported_kwargs(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Invoke ``fn`` passing only kwargs accepted by its signature (or all if ``**kwargs``)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    if has_var_kw:
        return fn(*args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
    return fn(*args, **filtered)


def _resolve_admission(
    requested: int | None,
    *,
    source_count: int | None = None,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
    mode: str = "auto",
) -> dict[str, Any]:
    """Resolve concurrency via ``_scout.resolve_effective_concurrency`` with zero upper clamp."""
    resolve_fn = getattr(_scout, "resolve_effective_concurrency", None)
    if callable(resolve_fn):
        res = _call_with_supported_kwargs(
            resolve_fn,
            requested,
            source_count=source_count,
            resource_probe=resource_probe,
            mode=mode,
        )
        if isinstance(res, Mapping):
            return dict(res)
    if requested is not None:
        effective = max(1, int(requested))
        admission_mode = "explicit_verbatim"
    else:
        cpu_budget = 4
        if source_count is not None and source_count > 0:
            effective = max(1, min(cpu_budget, int(source_count)))
        else:
            effective = cpu_budget
        admission_mode = "cpu_adaptive"
    return {
        "requested_concurrency": max(1, int(requested)) if requested is not None else None,
        "effective_concurrency": effective,
        "admission_mode": admission_mode,
        "host_free_ram_mb": None,
        "host_total_ram_mb": None,
        "host_cpu_count": 1,
        "ram_headroom_mb": None,
        "ram_budget_concurrency": None,
        "source_count": source_count,
        "per_source_ram_mb": None,
        "probe_source": "fallback_unknown",
        "pressure_throttled": False,
        "pressure_events": 0,
    }


def _clamp_hyper_concurrency(
    value: int | None,
    *,
    source_count: int | None = None,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
    mode: str = "auto",
) -> int:
    """Resolve hyper-parallel concurrency without any static upper clamp."""
    admission = _resolve_admission(
        value,
        source_count=source_count,
        resource_probe=resource_probe,
        mode=mode,
    )
    return int(admission["effective_concurrency"])


def _is_handoff_capsule(capsule: Mapping[str, Any]) -> bool:
    status = str(capsule.get("status") or "")
    if status == "HUMAN_HANDOFF_REQUIRED":
        return True
    block_reason = str(capsule.get("block_reason") or "")
    if block_reason in _HANDOFF_BLOCK_REASONS:
        return True
    handoff = capsule.get("handoff")
    return isinstance(handoff, Mapping) and bool(handoff.get("required"))


def _is_blocked_capsule(capsule: Mapping[str, Any]) -> bool:
    status = str(capsule.get("status") or "")
    if status == "BLOCKED":
        return True
    block_reason = str(capsule.get("block_reason") or "")
    return block_reason in _HARD_BLOCK_REASONS


def _deduplicate_capsules_safe(
    capsules: Sequence[Mapping[str, Any]],
    *,
    scout_cache: Any | None = None,
    cache_dir: str | Path | None = None,
    ttl_s: float = _DEFAULT_CACHE_TTL_S,
) -> dict[str, Any]:
    dedup_fn = getattr(scout_cache, "deduplicate_capsules", None) if scout_cache is not None else None
    if callable(dedup_fn):
        res = _call_with_supported_kwargs(
            dedup_fn,
            list(capsules),
            cache_dir=cache_dir,
            ttl_s=ttl_s,
        )
        if isinstance(res, Mapping) and "unique_capsules" in res and "dedup_stats" in res:
            return dict(res)

    unique_capsules: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    seen_urls: dict[str, str] = {}
    seen_hashes: dict[str, str] = {}
    url_dups = 0
    content_hash_dups = 0

    for raw in capsules:
        cap = dict(raw)
        raw_url = str(cap.get("url") or "").strip()
        canon_url = _canonicalize_url_safe(raw_url, scout_cache=scout_cache) if raw_url else ""
        content_hash = str(cap.get("content_hash") or "").strip() or _compute_content_hash_safe(
            cap, scout_cache=scout_cache
        )
        cap["canonical_url"] = canon_url
        cap["content_hash"] = content_hash

        if canon_url and canon_url in seen_urls:
            url_dups += 1
            duplicates.append(
                {
                    "url": raw_url,
                    "canonical_url": canon_url,
                    "reason": "canonical_url",
                    "duplicate_of": seen_urls[canon_url],
                }
            )
            continue

        if content_hash and content_hash in seen_hashes:
            content_hash_dups += 1
            duplicates.append(
                {
                    "url": raw_url,
                    "canonical_url": canon_url,
                    "reason": "content_hash",
                    "duplicate_of": seen_hashes[content_hash],
                }
            )
            continue

        if canon_url:
            seen_urls[canon_url] = raw_url
        if content_hash:
            seen_hashes[content_hash] = raw_url
        unique_capsules.append(cap)

    return {
        "unique_capsules": unique_capsules,
        "duplicates": duplicates,
        "dedup_stats": {
            "input_count": len(capsules),
            "unique_count": len(unique_capsules),
            "duplicates_removed": url_dups + content_hash_dups,
            "url_dups": url_dups,
            "content_hash_dups": content_hash_dups,
            "cross_run_content_hits": 0,
        },
    }


def _pyramid_tier_for_source_kind(source_kind: str) -> str:
    kind = str(source_kind or "web").lower()
    if kind in ("arxiv", "paper", "rfc"):
        return "primary_papers"
    if kind in ("github", "pypi", "repo"):
        return "reference_implementations"
    if kind in ("lab_blog", "docs"):
        return "lab_blogs_and_docs"
    return "community_and_web"


def _render_prior_art_dossier_markdown_fallback(dossier: Mapping[str, Any]) -> str:
    query = _neutralize_untrusted_fences(str(dossier.get("query") or ""))
    honesty = str(dossier.get("honesty_verification_status") or "unit_verified")
    scout_mode = str(dossier.get("scout_mode") or "mock")
    jev_mode = str(dossier.get("jev_mode") or "fallback")
    scoring_engine = str(dossier.get("scoring_engine") or "local_bm25_tfidf_fallback")
    summary = dossier.get("pyramid_summary") or {}
    tier_counts = summary.get("tier_counts") or {}
    entries = dossier.get("entries") or []
    blocked_urls = dossier.get("blocked_urls") or []
    handoff_urls = dossier.get("handoff_urls") or []
    receipts = dossier.get("receipts") or []

    lines: list[str] = [
        f"# Prior-Art Pyramid Dossier: {query}",
        "",
        (
            f"- **honesty_verification_status:** `{honesty}` | "
            f"**scout_mode:** `{scout_mode}` | "
            f"**jev_mode:** `{jev_mode}` | "
            f"**scoring_engine:** `{scoring_engine}`"
        ),
        f"- **total_entries:** `{int(summary.get('total_entries') or len(entries))}`",
        "",
        "## Pyramid Overview",
        "",
        "| Tier | Count |",
        "| :--- | ---: |",
    ]
    for tier in _PRIOR_ART_PYRAMID_TIERS:
        lines.append(f"| `{tier}` | {int(tier_counts.get(tier) or 0)} |")

    lines.extend(["", "## Prior-Art Entries", ""])
    if not entries:
        lines.append("- _No prior-art entries matched the minimum score threshold._")
    else:
        for entry in entries:
            citation = entry.get("citation") or {}
            title = _neutralize_untrusted_fences(str(citation.get("title") or citation.get("url") or "Source"))
            safe_url = _safe_http_url(citation.get("safe_url") or citation.get("url"))
            citation_label = f"[{title}]({safe_url})" if safe_url else title
            tier = str(citation.get("pyramid_tier") or "community_and_web")
            cid = _neutralize_untrusted_fences(str(citation.get("citation_id") or ""))
            mech = _neutralize_untrusted_fences(str(entry.get("core_mechanism") or ""))
            recomb = _neutralize_untrusted_fences(str(entry.get("box_a_z_recombination") or ""))
            takeaway = _neutralize_untrusted_fences(str(entry.get("falsifiable_takeaway") or ""))
            status = str(entry.get("honesty_verification_status") or honesty)
            score = float(entry.get("relevance_score") or 0.0)
            lines.extend(
                [
                    f"### {citation_label} (`{tier}`, score: {score:.2f})",
                    "",
                    UNTRUSTED_WEB_CONTENT_START,
                    f"- **Citation:** {citation_label} (`{cid}`)",
                    f"- **Core Mechanism:** {mech}",
                    f"- **Box A+Z Recombination:** {recomb}",
                    f"- **Falsifiable Takeaway:** {takeaway}",
                    f"- **Honesty Verification Status:** `{status}`",
                    UNTRUSTED_WEB_CONTENT_END,
                    "",
                ]
            )

    if blocked_urls or handoff_urls:
        lines.extend(["## Blocked & Human-Handoff Sources", ""])
        for item in handoff_urls:
            h_url = _neutralize_untrusted_fences(str(item.get("url") or ""))
            h_reason = _neutralize_untrusted_fences(str(item.get("reason") or "HUMAN_HANDOFF_REQUIRED"))
            lines.append(f"- `HUMAN_HANDOFF_REQUIRED` (`{h_reason}`) {h_url}")
        for item in blocked_urls:
            b_url = _neutralize_untrusted_fences(str(item.get("url") or ""))
            b_reason = _neutralize_untrusted_fences(str(item.get("reason") or "BLOCKED"))
            lines.append(f"- `{b_reason}` {b_url}")
        lines.append("")

    if receipts:
        lines.extend(["## Verifiable Receipts", ""])
        for receipt in receipts:
            rid = _neutralize_untrusted_fences(str(receipt.get("call_id") or receipt.get("id") or "receipt"))
            model = _neutralize_untrusted_fences(str(receipt.get("model") or JEV_HOSTED_MODEL_ID))
            lines.append(f"- `{rid}` (model: `{model}`)")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _build_prior_art_dossier_safe(
    query: str,
    evidence: Sequence[Mapping[str, Any]],
    *,
    honesty_label: str,
    scout_mode: str,
    jev_mode: str,
    scoring_engine: str,
    telemetry: Mapping[str, Any] | None = None,
    dedup_stats: Mapping[str, Any] | None = None,
    blocked_urls: Sequence[Mapping[str, Any]] = (),
    handoff_urls: Sequence[Mapping[str, Any]] = (),
    receipts: Sequence[Mapping[str, Any]] = (),
    metadata: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    reports_mod: Any | None = None
    try:
        reports_mod = _get_r7_reports()
    except ImportError:
        reports_mod = None

    build_fn = getattr(reports_mod, "build_prior_art_pyramid_dossier", None) if reports_mod is not None else None
    render_fn = getattr(reports_mod, "render_prior_art_dossier_markdown", None) if reports_mod is not None else None

    if callable(build_fn):
        dossier = _call_with_supported_kwargs(
            build_fn,
            query,
            list(evidence),
            honesty_label=honesty_label,
            scout_mode=scout_mode,
            jev_mode=jev_mode,
            scoring_engine=scoring_engine,
            telemetry=dict(telemetry) if telemetry is not None else None,
            dedup_stats=dict(dedup_stats) if dedup_stats is not None else None,
            blocked_urls=list(blocked_urls),
            handoff_urls=list(handoff_urls),
            receipts=list(receipts),
            metadata=dict(metadata) if metadata is not None else None,
        )
        if callable(render_fn):
            dossier_md = str(render_fn(dossier))
        else:
            dossier_md = _render_prior_art_dossier_markdown_fallback(dossier)
        return dict(dossier), dossier_md

    tier_buckets: dict[str, list[dict[str, Any]]] = {t: [] for t in _PRIOR_ART_PYRAMID_TIERS}
    entries: list[dict[str, Any]] = []
    router_mod: Any | None = None
    try:
        router_mod = _get_router()
    except ImportError:
        router_mod = None

    for item in evidence:
        url = str(item.get("url") or "").strip()
        classified = _classify_source_safe(url, router=router_mod)
        source_kind = str(item.get("source_kind") or classified.get("source_kind") or "web")
        tier = _pyramid_tier_for_source_kind(source_kind)
        title = str(item.get("title") or url or "Source")
        snippet = str(item.get("snippet") or "").strip()
        category = str(item.get("category") or "relevant")
        entry: dict[str, Any] = {
            "citation": {
                "title": title,
                "url": url,
                "safe_url": _safe_http_url(url),
                "final_url": str(item.get("final_url") or url),
                "source_kind": source_kind,
                "citation_id": str(item.get("citation_id") or classified.get("citation_id") or url),
                "pyramid_tier": tier,
                "content_sha256": str(item.get("content_sha256") or _sha256_text(snippet)),
            },
            "core_mechanism": str(item.get("core_mechanism") or snippet[:240] or title),
            "box_a_z_recombination": str(
                item.get("box_a_z_recombination")
                or f"Combine {source_kind} evidence from {title} with '{query}'."
            ),
            "falsifiable_takeaway": str(
                item.get("falsifiable_takeaway")
                or f"Verify {category} claim for '{query}' against primary source {url}."
            ),
            "honesty_verification_status": str(item.get("honesty_verification_status") or honesty_label),
            "category": category,
            "relevance_score": float(item.get("score") or 0.0),
            "scoring_engine": str(item.get("scoring_engine") or scoring_engine),
            "untrusted_content": True,
        }
        entries.append(entry)
        tier_buckets[tier].append(entry)

    tier_order = {name: idx for idx, name in enumerate(_PRIOR_ART_PYRAMID_TIERS)}
    entries.sort(key=lambda e: (tier_order.get(e["citation"]["pyramid_tier"], 99), -e["relevance_score"]))

    dossier_fb: dict[str, Any] = {
        "schema_version": "fractalpus.prior_art_pyramid.v1",
        "generated_utc": _utc_now_iso(),
        "query": query,
        "honesty_verification_status": honesty_label,
        "scout_mode": scout_mode,
        "jev_mode": jev_mode,
        "scoring_engine": scoring_engine,
        "pyramid_summary": {
            "total_entries": len(entries),
            "tier_counts": {t: len(tier_buckets[t]) for t in _PRIOR_ART_PYRAMID_TIERS},
            "telemetry": dict(telemetry) if telemetry is not None else {},
            "dedup_stats": dict(dedup_stats) if dedup_stats is not None else {},
        },
        "tiers": tier_buckets,
        "entries": entries,
        "blocked_urls": [dict(b) for b in blocked_urls],
        "handoff_urls": [dict(h) for h in handoff_urls],
        "receipts": [dict(r) for r in receipts],
        "metadata": dict(metadata) if metadata is not None else {},
    }
    return dossier_fb, _render_prior_art_dossier_markdown_fallback(dossier_fb)


def _write_prior_art_dossier_bundle_safe(dossier: Mapping[str, Any], out_path: str | Path) -> dict[str, str]:
    reports_mod: Any | None = None
    try:
        reports_mod = _get_r7_reports()
    except ImportError:
        reports_mod = None
    write_fn = getattr(reports_mod, "write_prior_art_dossier_bundle", None) if reports_mod is not None else None
    if callable(write_fn):
        res = write_fn(dossier, out_path)
        if isinstance(res, Mapping):
            return {str(k): str(v) for k, v in res.items()}

    target = Path(out_path)
    if target.exists() and target.is_dir():
        md_path = target / "prior_art_dossier.md"
        json_path = target / "prior_art_dossier.json"
    elif not target.suffix:
        target.mkdir(parents=True, exist_ok=True)
        md_path = target / "prior_art_dossier.md"
        json_path = target / "prior_art_dossier.json"
    elif target.suffix.lower() in (".md", ".markdown"):
        md_path = target
        json_path = target.with_suffix(".json")
    elif target.suffix.lower() == ".json":
        json_path = target
        md_path = target.with_suffix(".md")
    else:
        md_path = target.with_suffix(".md")
        json_path = target.with_suffix(".json")

    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_text = _render_prior_art_dossier_markdown_fallback(dossier)
    md_path.write_text(md_text, encoding="utf-8")
    json_path.write_text(json.dumps(dossier, indent=2) + "\n", encoding="utf-8")
    return {"markdown": str(md_path), "json": str(json_path)}


def _enforce_total_char_budget(
    evidence: Sequence[Mapping[str, Any]],
    max_total_chars: int,
) -> list[dict[str, Any]]:
    """Keep highest-scored items within ``max_total_chars`` snippet budget."""
    budget = max(0, int(max_total_chars))
    indexed = list(enumerate(evidence))
    indexed.sort(key=lambda pair: (-float(pair[1].get("score") or 0.0), pair[0]))

    remaining = budget
    kept: list[dict[str, Any]] = []
    for _idx, raw_item in indexed:
        if remaining <= 0:
            break
        item = dict(raw_item)
        snippet = str(item.get("snippet") or "")
        if len(snippet) > remaining:
            if remaining > 3:
                snippet = snippet[: remaining - 3].rstrip() + "..."
            else:
                snippet = snippet[:remaining]
            item["snippet"] = snippet
            item["capsule_chars"] = len(snippet)
        kept.append(item)
        remaining -= len(snippet)
    return kept


def render_markdown_capsule(result: Mapping[str, Any]) -> str:
    """Render a ``run_web_rag`` result dict as a compact Markdown evidence capsule."""
    query = str(result.get("query") or "")
    honesty_label = str(result.get("honesty_label") or "unit_verified")
    scout_mode = str(result.get("scout_mode") or "mock")
    jev_mode = str(result.get("jev_mode") or "fallback")
    cache_hit = bool(result.get("cache_hit", False))
    raw_chars = int(result.get("raw_chars") or 0)
    capsule_chars = int(result.get("capsule_chars") or 0)
    reduction_pct = float(result.get("reduction_pct") or 0.0)
    kept_count = int(result.get("kept_count") or 0)
    total_capsules = int(result.get("total_capsules") or 0)
    evidence = result.get("evidence") or []
    blocked_urls = result.get("blocked_urls") or []
    handoff_urls = result.get("handoff_urls") or []

    lines: list[str] = [
        f"# Evidence Capsule: {query}",
        "",
        (
            f"- **honesty_label:** `{honesty_label}` | "
            f"**scout_mode:** `{scout_mode}` | "
            f"**jev_mode:** `{jev_mode}` | "
            f"**cache_hit:** `{str(cache_hit).lower()}`"
        ),
        (
            f"- **compression:** `{raw_chars}` -> `{capsule_chars}` chars "
            f"(`{reduction_pct:.2f}%` reduction) | "
            f"**kept:** `{kept_count}/{total_capsules}`"
        ),
        "",
        "## Evidence",
        "",
    ]

    if not evidence:
        lines.append("- _No evidence matched the minimum score threshold._")
    else:
        lines.append(UNTRUSTED_WEB_CONTENT_START)
        for item in evidence:
            url = _neutralize_untrusted_fences(str(item.get("url") or "").strip())
            raw_title = str(item.get("title") or "").strip() or str(item.get("url") or "").strip()
            title = _neutralize_untrusted_fences(raw_title)
            category = str(item.get("category") or "relevant")
            score = float(item.get("score") or 0.0)
            snippet = _neutralize_untrusted_fences(str(item.get("snippet") or "").strip())
            lines.append(f"- [{title}]({url}) — `{category}` (score: {score:.2f}): {snippet}")
        lines.append(UNTRUSTED_WEB_CONTENT_END)

    if handoff_urls:
        lines.extend(["", "## Human Handoff Required", ""])
        for entry in handoff_urls:
            h_url = _neutralize_untrusted_fences(str(entry.get("url") or ""))
            h_reason = _neutralize_untrusted_fences(str(entry.get("reason") or "HUMAN_HANDOFF_REQUIRED"))
            lines.append(f"- `{h_reason}` {h_url}")

    if blocked_urls:
        lines.extend(["", "## Blocked URLs", ""])
        for entry in blocked_urls:
            b_url = str(entry.get("url") or "")
            b_reason = str(entry.get("reason") or "BLOCKED")
            b_detail = str(entry.get("detail") or "").strip()
            suffix = f" ({b_detail})" if b_detail else ""
            lines.append(f"- `{b_reason}` {b_url}{suffix}")

    return "\n".join(lines) + "\n"


def _empty_parsed(query: str) -> dict[str, Any]:
    return {
        "query": query,
        "jev_mode": "fallback",
        "jev_model": JEV_HOSTED_MODEL_ID,
        "scoring_engine": "local_bm25_tfidf_fallback",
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
    }


def _enrich_and_budget_evidence(
    evidence: Sequence[Mapping[str, Any]],
    url_meta_map: Mapping[str, Mapping[str, Any]],
    *,
    max_total_chars: int,
    default_scoring_engine: str | None = None,
    router: Any | None = None,
    include_fenced_content: bool = False,
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for raw_item in evidence:
        item = dict(raw_item)
        item_url = str(item.get("url") or "").strip()
        meta = url_meta_map.get(item_url)
        if meta is not None:
            item["final_url"] = meta["final_url"]
            item["content_sha256"] = meta["content_sha256"]
            item["http_status"] = meta["http_status"]
            item["byte_count"] = meta["byte_count"]
            item["block_reason"] = meta["block_reason"]
            if include_fenced_content and meta.get("source_kind"):
                item["source_kind"] = str(meta["source_kind"])
        else:
            snippet_text = str(item.get("snippet") or "")
            item["final_url"] = item_url
            item["content_sha256"] = _sha256_text(snippet_text)
            item["http_status"] = None
            item["byte_count"] = len(snippet_text.encode("utf-8"))
            item["block_reason"] = None
        item["untrusted_content"] = True
        if include_fenced_content:
            classified = _classify_source_safe(item_url, router=router)
            item.setdefault("source_kind", str(classified.get("source_kind") or "web"))
            item.setdefault("citation_id", str(classified.get("citation_id") or item_url))
            if default_scoring_engine is not None:
                item["scoring_engine"] = str(item.get("scoring_engine") or default_scoring_engine)
            item["fenced_content"] = _fence_untrusted_text(
                str(item.get("snippet") or ""),
                url=item_url,
                title=str(item.get("title") or ""),
            )
        enriched.append(item)
    return _enforce_total_char_budget(enriched, max_total_chars)


def _compute_honesty_label(effective_scout_mode: str, jev_mode: str, urls_succeeded: int) -> str:
    if effective_scout_mode == "live" and jev_mode == "live" and urls_succeeded > 0:
        return "live_verified"
    if effective_scout_mode == "live" and jev_mode != "live":
        return "live_verified_scout_fallback_jev"
    return "unit_verified"


def _compute_reduction_pct(raw_chars: int, capsule_chars: int) -> float:
    if raw_chars == 0:
        return 0.0
    return round(max(0.0, min(100.0, (1.0 - capsule_chars / raw_chars) * 100.0)), 2)


def run_web_rag(
    query: str,
    urls: list[str] | None = None,
    *,
    urls_file: str | Path | None = None,
    scout_mode: str = "auto",
    jev_live: bool | None = None,
    min_score: float = 0.25,
    max_total_chars: int = _DEFAULT_MAX_TOTAL_CHARS,
    browser_path: str = "",
    timeout_s: float = 15.0,
    max_concurrency: int | None = None,
    cache_dir: str | Path | None = None,
    cache_ttl_s: float = _DEFAULT_CACHE_TTL_S,
    no_cache: bool = False,
    strict_robots: bool = True,
    allow_private: bool = False,
    resolver: Callable[..., Any] | None = None,
    robots_fetcher: Callable[..., Any] | None = None,
    opener: Any = None,
    mock_transport: Any = None,
    jev_fn: Callable[..., Any] | None = None,
    router_fn: Callable[..., Any] | None = None,
    parent_event_id: str | None = None,
    emit_prior_art_dossier: bool = False,
    deduplicate: bool = False,
    prefer_ghost_hands: bool = False,
    max_per_domain: int | None = 3,
    min_host_interval_ms: float = 0.0,
    web_swarm_orchestrator: Any = None,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run the full R1 web RAG pipeline and return a compact evidence capsule."""
    # Step 1: Load URLs
    target_urls = _scout.load_urls(urls=urls, urls_file=urls_file)

    # Step 2: Validate ALL URLs up front with cul_url_guard
    url_guard = _get_url_guard()
    if scout_mode == "mock":
        guard_resolver = resolver if resolver is not None else _synthetic_mock_resolver
        guard_robots = robots_fetcher if robots_fetcher is not None else _synthetic_mock_robots_fetcher
    else:
        guard_resolver = resolver
        guard_robots = robots_fetcher

    allowed_urls: list[str] = []
    blocked_urls: list[dict[str, Any]] = []
    for u in target_urls:
        check = _guard_target_url_offline_safe(
            u,
            scout_mode=scout_mode,
            strict_robots=strict_robots,
            allow_private=allow_private,
            guard_resolver=guard_resolver,
            guard_robots=guard_robots,
            url_guard=url_guard,
        )
        if not check.allowed:
            blocked_urls.append(
                {
                    "url": u,
                    "reason": str(check.reason),
                    "detail": str(check.detail),
                }
            )
        else:
            allowed_urls.append(u)

    # Step 3: Per-URL cache lookup via cul_scout_cache v2
    use_cache = (not no_cache) and (cache_dir is not None) and bool(str(cache_dir).strip())
    scout_cache = _get_scout_cache() if (use_cache or deduplicate) else None
    capsules_by_url: dict[str, dict[str, Any]] = {}
    cache_hits = 0
    uncached_urls: list[str] = []
    cache_keys: dict[str, str] = {}

    if use_cache and scout_cache is not None:
        for u in allowed_urls:
            key = scout_cache.compute_url_cache_key(u, mode=scout_mode)
            cache_keys[u] = key
            cached = scout_cache.read_cache(cache_dir, key, ttl_s=cache_ttl_s)
            if isinstance(cached, dict):
                capsules_by_url[u] = dict(cached)
                cache_hits += 1
            else:
                uncached_urls.append(u)
    else:
        uncached_urls = list(allowed_urls)

    # Step 4: Route & fetch uncached allowed URLs
    router = _get_router()
    routes: dict[str, dict[str, Any]] = {}
    escalated_urls: list[str] = []
    used_live_cdp = False
    used_static_http_ok = False
    newly_fetched_urls: list[str] = []

    for u in uncached_urls:
        routes[u] = _call_with_supported_kwargs(
            router.route_url,
            u,
            query=query,
            scout_mode=scout_mode,
            jev_live=jev_live,
            prefer_ghost_hands=prefer_ghost_hands,
            parent_event_id=parent_event_id,
            router_fn=router_fn,
        )

    if uncached_urls:
        if scout_mode == "mock":
            mock_res = _call_with_supported_kwargs(
                _scout.scout_urls,
                uncached_urls,
                mode="mock",
                browser_path=browser_path,
                timeout_s=timeout_s,
                max_concurrency=max_concurrency,
                max_per_domain=max_per_domain,
                min_host_interval_ms=min_host_interval_ms,
                web_swarm_orchestrator=web_swarm_orchestrator,
                mock_transport=mock_transport,
                resource_probe=resource_probe,
                cache_dir=cache_dir if use_cache else None,
                cache_ttl_s=cache_ttl_s,
                no_cache=no_cache,
                strict_robots=strict_robots,
            )
            for cap in mock_res.get("capsules", []):
                u_key = str(cap.get("url") or "")
                capsules_by_url[u_key] = dict(cap)
                newly_fetched_urls.append(u_key)
        elif scout_mode == "auto":
            http_fetcher = _get_http_fetcher()
            static_urls = [u for u in uncached_urls if routes[u].get("route") != "live_cdp"]
            cdp_urls = [u for u in uncached_urls if routes[u].get("route") == "live_cdp"]
            to_escalate: list[str] = []

            for u in static_urls:
                fetch_res = http_fetcher.fetch_static_url(
                    u,
                    timeout_s=timeout_s,
                    strict_robots=strict_robots,
                    allow_private=allow_private,
                    opener=opener,
                    resolver=resolver,
                    robots_fetcher=robots_fetcher,
                )
                cap_copy = dict(fetch_res)
                if router.should_escalate_to_cdp(fetch_res):
                    to_escalate.append(u)
                    capsules_by_url[u] = cap_copy
                else:
                    capsules_by_url[u] = cap_copy
                    newly_fetched_urls.append(u)
                    if not cap_copy.get("error") and not cap_copy.get("block_reason"):
                        used_static_http_ok = True

            all_cdp_urls = list(dict.fromkeys(cdp_urls + to_escalate))
            if all_cdp_urls:
                try:
                    cdp_res = _call_with_supported_kwargs(
                        _scout.scout_urls,
                        all_cdp_urls,
                        mode="live",
                        browser_path=browser_path,
                        timeout_s=timeout_s,
                        max_concurrency=max_concurrency,
                        max_per_domain=max_per_domain,
                        min_host_interval_ms=min_host_interval_ms,
                        web_swarm_orchestrator=web_swarm_orchestrator,
                        mock_transport=mock_transport,
                        resource_probe=resource_probe,
                        cache_dir=cache_dir if use_cache else None,
                        cache_ttl_s=cache_ttl_s,
                        no_cache=no_cache,
                        strict_robots=strict_robots,
                    )
                    if cdp_res.get("mode") == "live":
                        used_live_cdp = True
                    for cap in cdp_res.get("capsules", []):
                        u_key = str(cap.get("url") or "")
                        capsules_by_url[u_key] = dict(cap)
                        newly_fetched_urls.append(u_key)
                        if u_key in to_escalate:
                            escalated_urls.append(u_key)
                except Exception as exc:
                    for u in to_escalate:
                        existing = dict(capsules_by_url.get(u, {"url": u}))
                        existing["escalation_skipped"] = str(exc)
                        capsules_by_url[u] = existing
                    for u in cdp_urls:
                        capsules_by_url[u] = {
                            "url": u,
                            "final_url": u,
                            "title": "",
                            "headings": [],
                            "text_blocks": [],
                            "code_blocks": [],
                            "links": [],
                            "console_errors": [],
                            "elapsed_ms": 0.0,
                            "error": str(exc),
                            "block_reason": None,
                        }
        else:  # scout_mode in ("live", "http", "ghost_hands")
            target_mode = "live" if scout_mode == "live" else scout_mode
            live_res = _call_with_supported_kwargs(
                _scout.scout_urls,
                uncached_urls,
                mode=target_mode,
                browser_path=browser_path,
                timeout_s=timeout_s,
                max_concurrency=max_concurrency,
                max_per_domain=max_per_domain,
                min_host_interval_ms=min_host_interval_ms,
                web_swarm_orchestrator=web_swarm_orchestrator,
                mock_transport=mock_transport,
                resource_probe=resource_probe,
                cache_dir=cache_dir if use_cache else None,
                cache_ttl_s=cache_ttl_s,
                no_cache=no_cache,
                strict_robots=strict_robots,
            )
            if live_res.get("mode") == "live":
                used_live_cdp = True
            for cap in live_res.get("capsules", []):
                u_key = str(cap.get("url") or "")
                capsules_by_url[u_key] = dict(cap)
                newly_fetched_urls.append(u_key)

    # Persist uncached healthy capsules into cul_scout_cache v2
    if use_cache and scout_cache is not None:
        for u in dict.fromkeys(newly_fetched_urls):
            cap = capsules_by_url.get(u)
            if cap and not cap.get("error") and not cap.get("block_reason"):
                key = cache_keys.get(u) or scout_cache.compute_url_cache_key(u, mode=scout_mode)
                scout_cache.write_cache(cache_dir, key, cap)

    ordered_capsules = [capsules_by_url[u] for u in allowed_urls if u in capsules_by_url]
    urls_succeeded = sum(1 for c in ordered_capsules if not c.get("error") and not c.get("block_reason"))
    urls_failed = len(blocked_urls) + (len(allowed_urls) - urls_succeeded)

    dedup_stats: dict[str, Any] | None = None
    if deduplicate:
        dedup_res = _deduplicate_capsules_safe(
            ordered_capsules,
            scout_cache=scout_cache,
            cache_dir=cache_dir if use_cache else None,
            ttl_s=cache_ttl_s,
        )
        ordered_capsules = list(dedup_res["unique_capsules"])
        dedup_stats = dict(dedup_res["dedup_stats"])

    if scout_mode == "mock":
        effective_scout_mode = "mock"
    elif used_live_cdp or used_static_http_ok:
        effective_scout_mode = "live"
    else:
        effective_scout_mode = scout_mode

    # Step 5: Adapt capsules & call cul_jev_parser
    url_meta_map: dict[str, dict[str, Any]] = {}
    for cap in ordered_capsules:
        meta = _extract_url_meta(cap)
        if meta["url"]:
            url_meta_map[meta["url"]] = meta

    if ordered_capsules:
        adapted = [_adapt_scout_capsule(c) for c in ordered_capsules]
        parsed = _call_with_supported_kwargs(
            _jev.parse_capsules,
            adapted,
            query,
            live=jev_live,
            min_score=min_score,
            jev_fn=jev_fn,
            parent_event_id=parent_event_id,
        )
    else:
        parsed = _empty_parsed(query)

    # Step 6 & 7: Enrich evidence items & enforce max_total_chars budget
    budgeted_evidence = _enrich_and_budget_evidence(
        parsed.get("evidence", []),
        url_meta_map,
        max_total_chars=max_total_chars,
    )
    raw_chars = int(parsed.get("raw_chars") or 0)
    capsule_chars = sum(len(str(e.get("snippet") or "")) for e in budgeted_evidence)
    total_capsules = int(parsed.get("total_capsules") or len(ordered_capsules))
    kept_count = len(budgeted_evidence)
    filtered_count = total_capsules - kept_count
    reduction_pct = _compute_reduction_pct(raw_chars, capsule_chars)

    # Step 8: Honest honesty_label
    jev_mode = str(parsed.get("jev_mode") or "fallback")
    honesty_label = _compute_honesty_label(effective_scout_mode, jev_mode, urls_succeeded)
    any_cache_hit = bool(parsed.get("cache_hit", False)) or (cache_hits > 0)

    result: dict[str, Any] = {
        "tool": "cul_web_rag",
        "query": query,
        "honesty_label": honesty_label,
        "scout_mode": effective_scout_mode,
        "jev_mode": jev_mode,
        "cache_hit": any_cache_hit,
        "raw_chars": raw_chars,
        "capsule_chars": capsule_chars,
        "reduction_pct": reduction_pct,
        "total_capsules": total_capsules,
        "kept_count": kept_count,
        "filtered_count": filtered_count,
        "urls_requested": len(target_urls),
        "urls_succeeded": urls_succeeded,
        "urls_failed": urls_failed,
        "blocked_urls": blocked_urls,
        "escalated_urls": escalated_urls,
        "evidence": budgeted_evidence,
    }
    if dedup_stats is not None:
        result["dedup_stats"] = dedup_stats
    if "jev_receipts" in parsed:
        result["jev_receipts"] = parsed["jev_receipts"]
    if "jev_receipt_count" in parsed:
        result["jev_receipt_count"] = parsed["jev_receipt_count"]

    if emit_prior_art_dossier:
        scoring_engine = (
            "hosted_jev_1.16.0" if jev_mode == "live" else "local_bm25_tfidf_fallback"
        )
        dossier, dossier_md = _build_prior_art_dossier_safe(
            query,
            budgeted_evidence,
            honesty_label=honesty_label,
            scout_mode=effective_scout_mode,
            jev_mode=jev_mode,
            scoring_engine=scoring_engine,
            dedup_stats=dedup_stats,
            blocked_urls=blocked_urls,
            receipts=parsed.get("jev_receipts") or (),
        )
        result["prior_art_dossier"] = dossier
        result["prior_art_markdown"] = dossier_md

    # Step 9: Render markdown with [UNTRUSTED_WEB_CONTENT] fences
    result["markdown"] = render_markdown_capsule(result)
    return result


def _wrap_opener_as_http_fetcher(
    opener: Any,
    *,
    timeout_s: float,
    strict_robots: bool,
    allow_private: bool,
    resolver: Callable[..., Any] | None,
    robots_fetcher: Callable[..., Any] | None,
) -> Callable[..., Any]:
    """Adapt an ``opener`` object into a callable compatible with ``scout_sources_hyper_parallel``."""

    def _fetch(url: str, **kwargs: Any) -> dict[str, Any]:
        http_fetcher = _get_http_fetcher()
        res = http_fetcher.fetch_static_url(
            url,
            timeout_s=float(kwargs.get("timeout_s", timeout_s)),
            strict_robots=bool(kwargs.get("strict_robots", strict_robots)),
            allow_private=bool(kwargs.get("allow_private", allow_private)),
            opener=opener,
            resolver=kwargs.get("resolver", resolver),
            robots_fetcher=kwargs.get("robots_fetcher", robots_fetcher),
        )
        return dict(res)

    return _fetch


def _route_urls_batch_safe(
    router: Any,
    urls: Sequence[str],
    *,
    query: str,
    scout_mode: str,
    jev_live: bool | None,
    prefer_ghost_hands: bool,
    max_concurrency: int | None,
    max_per_domain: int | None,
    parent_event_id: str | None,
    router_fn: Callable[..., Any] | None,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    batch_fn = getattr(router, "route_urls_batch", None)
    if callable(batch_fn):
        res = _call_with_supported_kwargs(
            batch_fn,
            list(urls),
            query=query,
            scout_mode=scout_mode,
            jev_live=jev_live,
            prefer_ghost_hands=prefer_ghost_hands,
            max_concurrency=max_concurrency,
            max_per_domain=max_per_domain,
            parent_event_id=parent_event_id,
            router_fn=router_fn,
            resource_probe=resource_probe,
        )
        if isinstance(res, Mapping):
            return dict(res)

    t0 = time.perf_counter()
    routes: dict[str, dict[str, Any]] = {}
    buckets: dict[str, list[str]] = {"static_http": [], "live_cdp": [], "ghost_hands": []}
    jev_receipts: list[dict[str, Any]] = []
    source_kind_counts: dict[str, int] = {}
    domain_counts: dict[str, int] = {}
    for u in urls:
        routed = dict(
            _call_with_supported_kwargs(
                router.route_url,
                u,
                query=query,
                scout_mode=scout_mode,
                jev_live=jev_live,
                prefer_ghost_hands=prefer_ghost_hands,
                parent_event_id=parent_event_id,
                router_fn=router_fn,
            )
        )
        bucket = str(routed.get("route") or "static_http")
        if prefer_ghost_hands and bucket == "live_cdp":
            routed["fallback_route"] = "static_http"
            routed["route"] = "ghost_hands"
            bucket = "ghost_hands"
        if bucket not in buckets:
            bucket = "static_http"
        buckets[bucket].append(u)
        routes[u] = routed
        receipt = routed.get("jev_receipt")
        if isinstance(receipt, Mapping):
            jev_receipts.append(dict(receipt))
        info = _classify_source_safe(u, router=router)
        kind = str(info.get("source_kind") or "web")
        source_kind_counts[kind] = source_kind_counts.get(kind, 0) + 1
        dom = str(info.get("domain") or "")
        if dom:
            domain_counts[dom] = domain_counts.get(dom, 0) + 1
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "routes": routes,
        "buckets": buckets,
        "jev_receipts": jev_receipts,
        "telemetry": {
            "elapsed_ms": elapsed_ms,
            "urls_routed": len(urls),
            "route_counts": {k: len(v) for k, v in buckets.items()},
            "source_kind_counts": source_kind_counts,
            "domain_counts": domain_counts,
            "max_concurrency_effective": max_concurrency,
            "max_per_domain": max_per_domain,
        },
    }


def _score_capsules_safe(
    router: Any,
    capsules: Sequence[Mapping[str, Any]],
    query: str,
    *,
    jev_live: bool | None,
    fail_closed_on_jev_error: bool,
    min_score: float,
    jev_fn: Callable[..., Any] | None,
    parent_event_id: str | None,
    max_workers: int | None,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    if not capsules:
        empty = _empty_parsed(query)
        empty["telemetry"] = {
            "scoring_elapsed_ms": 0.0,
            "estimated_serial_ms": 0.0,
            "scoring_speedup_x": 1.0,
            "workers_used": 0,
            "total_cost_usd_est": 0.0,
        }
        return empty

    score_fn = getattr(router, "score_capsules_with_jev_or_bm25", None)
    if callable(score_fn):
        scored = _call_with_supported_kwargs(
            score_fn,
            list(capsules),
            query,
            jev_live=jev_live,
            fail_closed_on_jev_error=fail_closed_on_jev_error,
            min_score=min_score,
            jev_fn=jev_fn,
            parent_event_id=parent_event_id,
            max_workers=max_workers,
            resource_probe=resource_probe,
        )
        if isinstance(scored, Mapping):
            return dict(scored)

    # Mid-wave fallback using cul_jev_parser before Wave-1 router scorer lands.
    t0 = time.perf_counter()
    adapted = [_adapt_scout_capsule(c) for c in capsules]
    parsed = _call_with_supported_kwargs(
        _jev.parse_capsules,
        adapted,
        query,
        live=jev_live,
        min_score=min_score,
        jev_fn=jev_fn,
        parent_event_id=parent_event_id,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    jev_mode = str(parsed.get("jev_mode") or "fallback")
    scoring_engine = (
        "hosted_jev_1.16.0" if jev_mode == "live" else "local_bm25_tfidf_fallback"
    )
    receipts = [dict(r) for r in (parsed.get("jev_receipts") or []) if isinstance(r, Mapping)]
    for receipt in receipts:
        receipt.setdefault("model", JEV_HOSTED_MODEL_ID)
    total_cost = sum(float(r.get("cost_usd_est") or 0.0) for r in receipts)
    return {
        "query": query,
        "jev_mode": jev_mode,
        "jev_model": JEV_HOSTED_MODEL_ID,
        "scoring_engine": scoring_engine,
        "fallback_reason": parsed.get("fallback_reason"),
        "cache_hit": bool(parsed.get("cache_hit", False)),
        "raw_chars": int(parsed.get("raw_chars") or 0),
        "capsule_chars": int(parsed.get("capsule_chars") or 0),
        "reduction_pct": float(parsed.get("reduction_pct") or 0.0),
        "total_capsules": int(parsed.get("total_capsules") or len(capsules)),
        "kept_count": int(parsed.get("kept_count") or len(parsed.get("evidence") or [])),
        "filtered_count": int(parsed.get("filtered_count") or 0),
        "evidence": list(parsed.get("evidence") or []),
        "jev_receipts": receipts,
        "jev_receipt_count": int(parsed.get("jev_receipt_count") or len(receipts)),
        "telemetry": {
            "scoring_elapsed_ms": elapsed_ms,
            "estimated_serial_ms": elapsed_ms,
            "scoring_speedup_x": 1.0,
            "workers_used": 1,
            "total_cost_usd_est": round(total_cost, 6),
        },
    }


def _scout_hyper_parallel_safe(
    urls: Sequence[str],
    *,
    query: str,
    scout_mode: str,
    effective_max_concurrency: int | None,
    max_per_domain: int | None,
    min_host_interval_ms: float,
    timeout_s: float,
    farm_wall_clock_s: float,
    strict_robots: bool,
    allow_private: bool,
    resolver: Callable[..., Any] | None,
    robots_fetcher: Callable[..., Any] | None,
    mock_transport: Any,
    http_fetcher: Callable[..., Any] | None,
    web_swarm_orchestrator: Any,
    browser_path: str,
    cache_dir: str | Path | None,
    cache_ttl_s: float,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    hp_fn = getattr(_scout, "scout_sources_hyper_parallel", None)
    if callable(hp_fn):
        res = _call_with_supported_kwargs(
            hp_fn,
            list(urls),
            query=query,
            mode=scout_mode,
            max_concurrency=effective_max_concurrency,
            max_per_domain=max_per_domain,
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
            cache_dir=cache_dir,
            cache_ttl_s=cache_ttl_s,
            no_cache=True,
            resource_probe=resource_probe,
        )
        if isinstance(res, Mapping):
            return dict(res)

    t0 = time.perf_counter()
    fallback_mode = "mock" if scout_mode == "mock" else ("live" if scout_mode == "live" else scout_mode)
    bridge_fallback_reason: str | None = "scout_sources_hyper_parallel_unavailable"
    capsules: list[dict[str, Any]] = []
    bridge_used = "mock_cdp"
    res_mode = "mock"

    if scout_mode == "http" or (scout_mode in ("auto", "ghost_hands") and http_fetcher is not None):
        fetcher = http_fetcher
        if fetcher is None:
            fetcher_mod = _get_http_fetcher()
            fetcher = lambda u, **_kw: fetcher_mod.fetch_static_url(  # noqa: E731
                u,
                timeout_s=timeout_s,
                strict_robots=strict_robots,
                allow_private=allow_private,
                resolver=resolver,
                robots_fetcher=robots_fetcher,
            )
        for u in urls:
            capsules.append(dict(fetcher(u)))
        bridge_used = "static_http"
        res_mode = "http"
    else:
        scout_res = _call_with_supported_kwargs(
            _scout.scout_urls,
            list(urls),
            mode=fallback_mode if fallback_mode in ("mock", "live", "auto") else "mock",
            browser_path=browser_path,
            timeout_s=timeout_s,
            max_concurrency=effective_max_concurrency,
            max_per_domain=max_per_domain,
            min_host_interval_ms=min_host_interval_ms,
            web_swarm_orchestrator=web_swarm_orchestrator,
            mock_transport=mock_transport,
            cache_dir=None,
            cache_ttl_s=cache_ttl_s,
            no_cache=True,
            strict_robots=strict_robots,
            hyper_parallel=True,
        )
        capsules = [dict(c) for c in (scout_res.get("capsules") or [])]
        res_mode = str(scout_res.get("mode") or "mock")
        bridge_used = "cdp_live" if res_mode == "live" else "mock_cdp"

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    serial_est = round(sum(float(c.get("elapsed_ms") or 0.0) for c in capsules), 2) or elapsed_ms
    speedup = round(serial_est / elapsed_ms, 2) if elapsed_ms > 0 else 1.0
    kind_counts: dict[str, int] = {}
    for c in capsules:
        k = str(c.get("source_kind") or _classify_source_safe(str(c.get("url") or "")).get("source_kind") or "web")
        kind_counts[k] = kind_counts.get(k, 0) + 1

    return {
        "tool": "cul_research_scout",
        "engine": "hyper_parallel",
        "mode": res_mode,
        "honesty_label": "live_verified" if bridge_used in ("static_http", "cdp_live") else "unit_verified",
        "urls_requested": len(urls),
        "urls_succeeded": sum(1 for c in capsules if not c.get("error") and not c.get("block_reason")),
        "urls_failed": sum(1 for c in capsules if c.get("error") or c.get("block_reason")),
        "capsules": capsules,
        "telemetry": {
            "max_concurrency_requested": effective_max_concurrency,
            "max_concurrency_effective": effective_max_concurrency,
            "max_per_domain": max_per_domain,
            "max_in_flight": 1 if urls else 0,
            "per_domain_peak": {},
            "parallel_elapsed_ms": elapsed_ms,
            "estimated_serial_ms": serial_est,
            "wall_clock_speedup_x": speedup,
            "serial_mode": "estimated_sum",
            "bridge_used": bridge_used,
            "bridge_fallback_reason": bridge_fallback_reason,
            "source_kind_counts": kind_counts,
        },
    }


def run_sota_prior_art_research(
    query: str,
    urls: list[str] | None = None,
    *,
    urls_file: str | Path | None = None,
    scout_mode: str = "auto",
    prefer_ghost_hands: bool = False,
    jev_live: bool | None = None,
    fail_closed_on_jev_error: bool = False,
    min_score: float = 0.25,
    max_total_chars: int = _DEFAULT_MAX_TOTAL_CHARS,
    max_concurrency: int | None = None,
    max_per_domain: int | None = 3,
    min_host_interval_ms: float = 0.0,
    timeout_s: float = 15.0,
    farm_wall_clock_s: float = 120.0,
    browser_path: str = "",
    cache_dir: str | Path | None = None,
    cache_ttl_s: float = _DEFAULT_CACHE_TTL_S,
    no_cache: bool = False,
    strict_robots: bool = True,
    allow_private: bool = False,
    resolver: Callable[..., Any] | None = None,
    robots_fetcher: Callable[..., Any] | None = None,
    opener: Any = None,
    mock_transport: Any = None,
    web_swarm_orchestrator: Any = None,
    jev_fn: Callable[..., Any] | None = None,
    router_fn: Callable[..., Any] | None = None,
    parent_event_id: str | None = None,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run the hyper-parallel SOTA Prior-Art Research Engine pipeline.

    Uses live OS RAM/CPU dynamic admission control when ``max_concurrency`` is
    ``None``, and honors explicit positive integer concurrency values verbatim
    with zero static upper clamp. Orchestrates SSRF/robots preflight,
    canonicalized per-URL cache lookup with staleness telemetry, batch routing
    (``static_http`` / ``live_cdp`` / ``ghost_hands``), hyper-parallel scouting,
    fail-closed ``HUMAN_HANDOFF_REQUIRED`` isolation, semantic deduplication,
    hosted ``jev-1.16.0`` scoring with ``$0`` local deterministic BM25/TF-IDF
    fallback, and Prior-Art Pyramid Dossier emission.
    """
    pipeline_t0 = time.perf_counter()
    effective_max_per_domain: int | None = (
        None if max_per_domain is None else max(1, int(max_per_domain))
    )

    # Step 1: Load URLs + upfront cul_url_guard SSRF & robots preflight
    target_urls = _scout.load_urls(urls=urls, urls_file=urls_file)
    admission = _resolve_admission(
        max_concurrency,
        source_count=len(target_urls) or None,
        resource_probe=resource_probe,
        mode=scout_mode,
    )
    effective_max_concurrency = int(admission["effective_concurrency"])
    url_guard = _get_url_guard()
    if scout_mode == "mock":
        guard_resolver = resolver if resolver is not None else _synthetic_mock_resolver
        guard_robots = robots_fetcher if robots_fetcher is not None else _synthetic_mock_robots_fetcher
    else:
        guard_resolver = resolver
        guard_robots = robots_fetcher

    allowed_urls: list[str] = []
    blocked_urls: list[dict[str, Any]] = []
    blocked_seen: set[str] = set()
    for u in target_urls:
        check = _guard_target_url_offline_safe(
            u,
            scout_mode=scout_mode,
            strict_robots=strict_robots,
            allow_private=allow_private,
            guard_resolver=guard_resolver,
            guard_robots=guard_robots,
            url_guard=url_guard,
        )
        if not check.allowed:
            blocked_urls.append(
                {
                    "url": u,
                    "reason": str(check.reason),
                    "detail": str(check.detail),
                }
            )
            blocked_seen.add(u)
        else:
            allowed_urls.append(u)

    # Step 2: Per-URL cache lookup via canonicalized keys and metadata
    use_cache = (not no_cache) and (cache_dir is not None) and bool(str(cache_dir).strip())
    scout_cache = _get_scout_cache()
    cache_stats: dict[str, Any] = {
        "enabled": use_cache,
        "cache_hits": 0,
        "cache_stale_misses": 0,
        "cache_fresh_misses": 0,
        "cache_writes": 0,
        "ttl_s": float(cache_ttl_s),
    }
    capsules_by_url: dict[str, dict[str, Any]] = {}
    cache_keys: dict[str, str] = {}
    canonical_urls: dict[str, str] = {}
    uncached_urls: list[str] = []

    read_meta_fn = getattr(scout_cache, "read_cache_with_metadata", None)
    for u in allowed_urls:
        canon_u = _canonicalize_url_safe(u, scout_cache=scout_cache)
        canonical_urls[u] = canon_u
        key = scout_cache.compute_url_cache_key(canon_u, mode=scout_mode)
        cache_keys[u] = key
        if not use_cache:
            uncached_urls.append(u)
            continue

        if callable(read_meta_fn):
            meta = read_meta_fn(cache_dir, key, ttl_s=cache_ttl_s)
            if isinstance(meta, Mapping) and meta.get("hit") and isinstance(meta.get("payload"), dict):
                capsules_by_url[u] = dict(meta["payload"])
                cache_stats["cache_hits"] += 1
            else:
                reason = str(meta.get("reason") or "") if isinstance(meta, Mapping) else ""
                is_stale = bool(meta.get("stale")) if isinstance(meta, Mapping) else False
                if is_stale or reason == "expired":
                    cache_stats["cache_stale_misses"] += 1
                else:
                    cache_stats["cache_fresh_misses"] += 1
                uncached_urls.append(u)
        else:
            cached = scout_cache.read_cache(cache_dir, key, ttl_s=cache_ttl_s)
            if isinstance(cached, dict):
                capsules_by_url[u] = dict(cached)
                cache_stats["cache_hits"] += 1
            else:
                cache_stats["cache_fresh_misses"] += 1
                uncached_urls.append(u)

    # Step 3: Batch route uncached URLs (static_http / live_cdp / ghost_hands)
    router = _get_router()
    route_batch = _route_urls_batch_safe(
        router,
        uncached_urls,
        query=query,
        scout_mode=scout_mode,
        jev_live=jev_live,
        prefer_ghost_hands=prefer_ghost_hands,
        max_concurrency=max_concurrency,
        max_per_domain=effective_max_per_domain,
        parent_event_id=parent_event_id,
        router_fn=router_fn,
        resource_probe=resource_probe,
    )
    router_receipts = [dict(r) for r in (route_batch.get("jev_receipts") or []) if isinstance(r, Mapping)]
    router_telemetry = dict(route_batch.get("telemetry") or {})

    # Step 4: Hyper-parallel fan-out (unbounded / live-RAM-adaptive)
    scout_telemetry: dict[str, Any] = {
        "max_concurrency_requested": None if max_concurrency is None else max(1, int(max_concurrency)),
        "max_concurrency_effective": effective_max_concurrency,
        "effective_concurrency": effective_max_concurrency,
        "admission_mode": admission.get("admission_mode"),
        "host_free_ram_mb": admission.get("host_free_ram_mb"),
        "host_total_ram_mb": admission.get("host_total_ram_mb"),
        "host_cpu_count": admission.get("host_cpu_count"),
        "ram_headroom_mb": admission.get("ram_headroom_mb"),
        "ram_budget_concurrency": admission.get("ram_budget_concurrency"),
        "pressure_throttled": bool(admission.get("pressure_throttled", False)),
        "pressure_events": int(admission.get("pressure_events", 0)),
        "min_observed_free_ram_mb": admission.get("host_free_ram_mb"),
        "domain_rate_limit_events": {},
        "max_per_domain": effective_max_per_domain,
        "max_in_flight": 0,
        "per_domain_peak": {},
        "parallel_elapsed_ms": 0.0,
        "estimated_serial_ms": 0.0,
        "wall_clock_speedup_x": 1.0,
        "serial_mode": "estimated_sum",
        "bridge_used": "cache_only" if not uncached_urls else "mock_cdp",
        "bridge_fallback_reason": None,
        "source_kind_counts": {},
    }
    scout_res_mode = scout_mode
    newly_fetched_urls: set[str] = set()

    if uncached_urls:
        effective_http_fetcher: Callable[..., Any] | None = None
        if opener is not None:
            effective_http_fetcher = _wrap_opener_as_http_fetcher(
                opener,
                timeout_s=timeout_s,
                strict_robots=strict_robots,
                allow_private=allow_private,
                resolver=guard_resolver,
                robots_fetcher=guard_robots,
            )
        effective_scout_arg = scout_mode
        if prefer_ghost_hands and scout_mode in ("auto", "live"):
            effective_scout_arg = "ghost_hands"

        scout_res = _scout_hyper_parallel_safe(
            uncached_urls,
            query=query,
            scout_mode=effective_scout_arg,
            effective_max_concurrency=max_concurrency,
            max_per_domain=effective_max_per_domain,
            min_host_interval_ms=min_host_interval_ms,
            timeout_s=timeout_s,
            farm_wall_clock_s=farm_wall_clock_s,
            strict_robots=strict_robots,
            allow_private=allow_private,
            resolver=guard_resolver,
            robots_fetcher=guard_robots,
            mock_transport=mock_transport,
            http_fetcher=effective_http_fetcher,
            web_swarm_orchestrator=web_swarm_orchestrator,
            browser_path=browser_path,
            cache_dir=cache_dir if use_cache else None,
            cache_ttl_s=cache_ttl_s,
            resource_probe=resource_probe,
        )
        scout_res_mode = str(scout_res.get("mode") or scout_mode)
        if isinstance(scout_res.get("telemetry"), Mapping):
            scout_telemetry.update(dict(scout_res["telemetry"]))
        for cap in scout_res.get("capsules", []):
            u_key = str(cap.get("url") or "")
            if u_key:
                capsules_by_url[u_key] = dict(cap)
                newly_fetched_urls.add(u_key)

    # Step 5: Isolate HUMAN_HANDOFF_REQUIRED and scout-level BLOCKED URLs (never cached/scored)
    handoff_urls: list[dict[str, Any]] = []
    handoff_seen: set[str] = set()
    healthy_capsules: list[dict[str, Any]] = []
    failed_capsule_count = 0

    for u in allowed_urls:
        cap = capsules_by_url.get(u)
        if cap is None:
            continue
        if _is_handoff_capsule(cap):
            handoff_info = cap.get("handoff") if isinstance(cap.get("handoff"), Mapping) else {}
            reason = str(
                handoff_info.get("reason")
                or cap.get("block_reason")
                or "HUMAN_HANDOFF_REQUIRED"
            )
            if u not in handoff_seen:
                handoff_urls.append(
                    {
                        "url": u,
                        "status": "HUMAN_HANDOFF_REQUIRED",
                        "reason": reason,
                        "detail": str(cap.get("error") or handoff_info.get("detail") or ""),
                    }
                )
                handoff_seen.add(u)
            failed_capsule_count += 1
            continue

        if _is_blocked_capsule(cap):
            b_reason = str(cap.get("block_reason") or "BLOCKED")
            if u not in blocked_seen:
                blocked_urls.append(
                    {
                        "url": u,
                        "reason": b_reason,
                        "detail": str(cap.get("error") or ""),
                    }
                )
                blocked_seen.add(u)
            failed_capsule_count += 1
            continue

        if cap.get("error") or cap.get("block_reason"):
            failed_capsule_count += 1
            continue

        healthy_capsules.append(cap)

    urls_succeeded = len(healthy_capsules)
    urls_failed = max(0, len(target_urls) - urls_succeeded)

    # Step 6: Semantic deduplication + persist unique newly fetched healthy capsules to cache
    dedup_res = _deduplicate_capsules_safe(
        healthy_capsules,
        scout_cache=scout_cache,
        cache_dir=cache_dir if use_cache else None,
        ttl_s=cache_ttl_s,
    )
    unique_capsules = list(dedup_res["unique_capsules"])
    dedup_stats = dict(dedup_res["dedup_stats"])

    if use_cache:
        for cap in unique_capsules:
            u = str(cap.get("url") or "")
            if u not in newly_fetched_urls:
                continue
            canon_u = canonical_urls.get(u) or _canonicalize_url_safe(u, scout_cache=scout_cache)
            key = cache_keys.get(u) or scout_cache.compute_url_cache_key(canon_u, mode=scout_mode)
            content_hash = str(cap.get("content_hash") or "").strip() or _compute_content_hash_safe(
                cap, scout_cache=scout_cache
            )
            _call_with_supported_kwargs(
                scout_cache.write_cache,
                cache_dir,
                key,
                cap,
                canonical_url=canon_u,
                content_hash=content_hash,
                ttl_s=cache_ttl_s,
            )
            cache_stats["cache_writes"] += 1

    # Step 7: Score & classify unique capsules via hosted jev-1.16.0 or $0 local BM25/TF-IDF fallback
    scored = _score_capsules_safe(
        router,
        unique_capsules,
        query,
        jev_live=jev_live,
        fail_closed_on_jev_error=fail_closed_on_jev_error,
        min_score=min_score,
        jev_fn=jev_fn,
        parent_event_id=parent_event_id,
        max_workers=max_concurrency,
        resource_probe=resource_probe,
    )

    # Step 8: Enrich evidence metadata, enforce max_total_chars, compute honest labels
    url_meta_map: dict[str, dict[str, Any]] = {}
    for cap in unique_capsules:
        meta = _extract_url_meta(cap)
        if meta["url"]:
            url_meta_map[meta["url"]] = meta

    scoring_engine = str(scored.get("scoring_engine") or "local_bm25_tfidf_fallback")
    budgeted_evidence = _enrich_and_budget_evidence(
        scored.get("evidence", []),
        url_meta_map,
        max_total_chars=max_total_chars,
        default_scoring_engine=scoring_engine,
        router=router,
        include_fenced_content=True,
    )

    raw_chars = int(scored.get("raw_chars") or 0)
    if raw_chars == 0 and unique_capsules:
        raw_chars = sum(len(_canonical_capsule_text(c)) for c in unique_capsules)
    capsule_chars = sum(len(str(e.get("snippet") or "")) for e in budgeted_evidence)
    total_capsules = int(scored.get("total_capsules") or len(unique_capsules))
    kept_count = len(budgeted_evidence)
    filtered_count = max(0, total_capsules - kept_count)
    reduction_pct = _compute_reduction_pct(raw_chars, capsule_chars)

    bridge_used = str(scout_telemetry.get("bridge_used") or "")
    if scout_mode == "mock" or bridge_used == "mock_cdp" or scout_res_mode == "mock":
        effective_scout_mode = "mock"
    elif urls_succeeded > 0:
        effective_scout_mode = "live"
    else:
        effective_scout_mode = scout_res_mode

    jev_mode = str(scored.get("jev_mode") or "fallback")
    honesty_label = _compute_honesty_label(effective_scout_mode, jev_mode, urls_succeeded)
    any_cache_hit = bool(scored.get("cache_hit", False)) or (int(cache_stats["cache_hits"]) > 0)

    scoring_receipts = [dict(r) for r in (scored.get("jev_receipts") or []) if isinstance(r, Mapping)]
    all_receipts = router_receipts + scoring_receipts
    scoring_telemetry = dict(scored.get("telemetry") or {})
    total_pipeline_elapsed_ms = round((time.perf_counter() - pipeline_t0) * 1000.0, 2)

    merged_telemetry: dict[str, Any] = dict(scout_telemetry)
    merged_telemetry["router"] = router_telemetry
    merged_telemetry["scoring"] = scoring_telemetry
    merged_telemetry["scoring_elapsed_ms"] = float(scoring_telemetry.get("scoring_elapsed_ms") or 0.0)
    merged_telemetry["total_cost_usd_est"] = float(scoring_telemetry.get("total_cost_usd_est") or 0.0)
    merged_telemetry["total_pipeline_elapsed_ms"] = total_pipeline_elapsed_ms

    # Step 9: Emit structured Prior-Art Pyramid Dossier (JSON + Markdown)
    prior_art_dossier, prior_art_markdown = _build_prior_art_dossier_safe(
        query,
        budgeted_evidence,
        honesty_label=honesty_label,
        scout_mode=effective_scout_mode,
        jev_mode=jev_mode,
        scoring_engine=scoring_engine,
        telemetry=merged_telemetry,
        dedup_stats=dedup_stats,
        blocked_urls=blocked_urls,
        handoff_urls=handoff_urls,
        receipts=all_receipts,
        metadata={
            "engine": "hyper_parallel_sota_research",
            "jev_model": str(scored.get("jev_model") or JEV_HOSTED_MODEL_ID),
            "cache_stats": cache_stats,
            "fallback_reason": scored.get("fallback_reason"),
        },
    )

    # Step 10: Return full structured result
    result: dict[str, Any] = {
        "tool": "cul_web_rag",
        "engine": "hyper_parallel_sota_research",
        "query": query,
        "honesty_label": honesty_label,
        "scout_mode": effective_scout_mode,
        "jev_mode": jev_mode,
        "jev_model": str(scored.get("jev_model") or JEV_HOSTED_MODEL_ID),
        "scoring_engine": scoring_engine,
        "fallback_reason": scored.get("fallback_reason"),
        "cache_hit": any_cache_hit,
        "raw_chars": raw_chars,
        "capsule_chars": capsule_chars,
        "reduction_pct": reduction_pct,
        "total_capsules": total_capsules,
        "kept_count": kept_count,
        "filtered_count": filtered_count,
        "urls_requested": len(target_urls),
        "urls_succeeded": urls_succeeded,
        "urls_failed": urls_failed,
        "blocked_urls": blocked_urls,
        "handoff_urls": handoff_urls,
        "escalated_urls": [],
        "evidence": budgeted_evidence,
        "jev_receipts": all_receipts,
        "jev_receipt_count": len(all_receipts),
        "telemetry": merged_telemetry,
        "cache_stats": cache_stats,
        "dedup_stats": dedup_stats,
        "prior_art_dossier": prior_art_dossier,
        "prior_art_markdown": prior_art_markdown,
    }
    result["markdown"] = render_markdown_capsule(result)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Single-command web RAG pipeline and hyper-parallel SOTA Prior-Art Research Engine."
    )
    parser.add_argument("--query", required=True, help="Research query to score evidence against.")
    parser.add_argument(
        "--urls",
        nargs="*",
        default=None,
        help="Target URLs (space- or comma-separated).",
    )
    parser.add_argument(
        "--urls-file",
        default=None,
        help="Path to JSON file containing a list of URLs or {'urls': [...]}.",
    )
    parser.add_argument(
        "--scout-mode",
        choices=("mock", "live", "auto", "http", "ghost_hands"),
        default="auto",
        help="Scout mode: auto (default), mock, live, http, or ghost_hands.",
    )
    parser.add_argument(
        "--jev-live",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable/disable hosted jev-1.16.0 API calls (default: auto based on credentials).",
    )
    parser.add_argument(
        "--min-score",
        type=float,
        default=0.25,
        help="Minimum relevance score to retain evidence (default: 0.25).",
    )
    parser.add_argument(
        "--max-total-chars",
        type=int,
        default=_DEFAULT_MAX_TOTAL_CHARS,
        help=f"Maximum total snippet characters retained in evidence (default: {_DEFAULT_MAX_TOTAL_CHARS}).",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Output format: markdown (default) or json.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Shorthand for --format json.",
    )
    parser.add_argument(
        "--out",
        default="",
        help="Optional path to write the rendered output.",
    )
    parser.add_argument(
        "--browser-path",
        default="",
        help="Optional explicit path to Chromium/Edge binary for live mode.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="Per-command timeout in seconds (default: 15.0).",
    )
    parser.add_argument(
        "--max-concurrency",
        type=int,
        default=None,
        help="Maximum concurrent sources/tabs (default: None, live-RAM-adaptive unbounded; explicit positive integers honored verbatim).",
    )
    parser.add_argument(
        "--max-per-domain",
        type=int,
        default=3,
        help="Maximum concurrent requests per domain (default: 3).",
    )
    parser.add_argument(
        "--hyper-parallel",
        action="store_true",
        help="Run the hyper-parallel SOTA Prior-Art Research Engine with live-RAM-adaptive admission control.",
    )
    parser.add_argument(
        "--prior-art-dossier",
        action="store_true",
        help="Emit the structured Prior-Art Pyramid Dossier (JSON + Markdown).",
    )
    parser.add_argument(
        "--prefer-ghost-hands",
        action="store_true",
        help="Promote live_cdp routes to ghost_hands when WebSwarmOrchestrator is available.",
    )
    parser.add_argument(
        "--dossier-out",
        default="",
        help="Optional path/directory to write the Prior-Art Pyramid Dossier bundle.",
    )
    parser.add_argument(
        "--cache-dir",
        default="",
        help="Optional directory for per-URL cul_scout_cache v2 caching.",
    )
    parser.add_argument(
        "--cache-ttl-s",
        type=float,
        default=_DEFAULT_CACHE_TTL_S,
        help=f"Cache TTL in seconds (default: {int(_DEFAULT_CACHE_TTL_S)}).",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass cache reads and writes for this run.",
    )
    parser.add_argument(
        "--strict-robots",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enforce robots.txt checks (default: --strict-robots).",
    )
    parser.add_argument(
        "--parent-event-id",
        default=None,
        help="Optional parent telemetry/event ID propagated to router and Jev parser.",
    )
    args = parser.parse_args(argv)

    max_concurrency = args.max_concurrency
    output_format = "json" if args.json else args.format
    try:
        if args.hyper_parallel:
            result = run_sota_prior_art_research(
                args.query,
                urls=args.urls,
                urls_file=args.urls_file,
                scout_mode=args.scout_mode,
                prefer_ghost_hands=args.prefer_ghost_hands,
                jev_live=args.jev_live,
                fail_closed_on_jev_error=bool(args.jev_live is True),
                min_score=args.min_score,
                max_total_chars=args.max_total_chars,
                max_concurrency=max_concurrency,
                max_per_domain=args.max_per_domain,
                timeout_s=args.timeout,
                browser_path=args.browser_path,
                cache_dir=args.cache_dir or None,
                cache_ttl_s=args.cache_ttl_s,
                no_cache=args.no_cache,
                strict_robots=args.strict_robots,
                parent_event_id=args.parent_event_id,
            )
        else:
            result = run_web_rag(
                args.query,
                urls=args.urls,
                urls_file=args.urls_file,
                scout_mode=args.scout_mode,
                jev_live=args.jev_live,
                min_score=args.min_score,
                max_total_chars=args.max_total_chars,
                browser_path=args.browser_path,
                timeout_s=args.timeout,
                max_concurrency=max_concurrency,
                cache_dir=args.cache_dir or None,
                cache_ttl_s=args.cache_ttl_s,
                no_cache=args.no_cache,
                strict_robots=args.strict_robots,
                parent_event_id=args.parent_event_id,
                emit_prior_art_dossier=bool(args.prior_art_dossier or args.dossier_out),
                prefer_ghost_hands=args.prefer_ghost_hands,
                max_per_domain=args.max_per_domain,
            )
    except RuntimeError as exc:
        err_payload = {
            "status": "error",
            "error": str(exc),
            "jev_mode": "error",
        }
        err_text = json.dumps(err_payload, indent=2) + "\n"
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(err_text, encoding="utf-8")
        print(err_text, end="")
        return 2

    if args.dossier_out and isinstance(result.get("prior_art_dossier"), Mapping):
        _write_prior_art_dossier_bundle_safe(result["prior_art_dossier"], args.dossier_out)

    if output_format == "json":
        text = json.dumps(result, indent=2) + "\n"
    elif args.prior_art_dossier and result.get("prior_art_markdown"):
        text = str(result["prior_art_markdown"])
    else:
        text = result["markdown"]

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")

    print(text, end="")

    blocked = result.get("blocked_urls") or []
    has_ssrf_block = any(b.get("reason") == "BLOCKED_SSRF" for b in blocked)
    all_blocked = int(result.get("urls_requested") or 0) > 0 and len(blocked) >= int(
        result.get("urls_requested") or 0
    )
    if has_ssrf_block or all_blocked:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
