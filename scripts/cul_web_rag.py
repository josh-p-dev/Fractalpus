#!/usr/bin/env python3
"""Single-command web RAG pipeline: url_guard -> cache -> router -> scout/http -> jev_parser.

Zero ``sys.path`` mutations; loads sibling modules via ``_sibling_loader``.
Defaults to deterministic offline/mock mode so it runs without a browser or
network connection and emits a compact ``/research-plan``-ready Markdown
evidence capsule with ``[UNTRUSTED_WEB_CONTENT]`` fences.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import hashlib
import importlib.util
import inspect
import json
from pathlib import Path
from typing import Any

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
_scout = load_sibling_module("cul_research_scout", base_dir=_SCRIPTS_DIR)
_jev = load_sibling_module("cul_jev_parser", base_dir=_SCRIPTS_DIR)

_DEFAULT_MAX_TOTAL_CHARS = 16_000
_DEFAULT_CACHE_TTL_S = 3600.0
_MOCK_SYNTHETIC_IP = "93.184.216.34"


def _get_url_guard() -> Any:
    return load_sibling_module("cul_url_guard", base_dir=_SCRIPTS_DIR)


def _get_http_fetcher() -> Any:
    return load_sibling_module("cul_http_fetcher", base_dir=_SCRIPTS_DIR)


def _get_scout_cache() -> Any:
    return load_sibling_module("cul_scout_cache", base_dir=_SCRIPTS_DIR)


def _get_router() -> Any:
    return load_sibling_module("cul_web_rag_router", base_dir=_SCRIPTS_DIR)


def _synthetic_mock_resolver(_hostname: str) -> list[str]:
    """Resolve synthetic offline hostnames to a safe public IP literal."""
    return [_MOCK_SYNTHETIC_IP]


def _synthetic_mock_robots_fetcher(_url: str) -> tuple[int, str]:
    """Allow-all robots fetcher used only in offline mock mode."""
    return (200, "User-agent: *\nAllow: /\n")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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
    }


def _adapt_scout_capsule(capsule: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a ``cul_research_scout`` or ``cul_http_fetcher`` capsule into ``cul_jev_parser`` input."""
    url = str(capsule.get("url") or "").strip()
    title = str(capsule.get("title") or "").strip()

    if isinstance(capsule.get("html"), str) and capsule.get("html"):
        return {"url": url, "title": title, "html": capsule["html"]}
    if isinstance(capsule.get("text"), str) and capsule.get("text"):
        return {"url": url, "title": title, "text": capsule["text"]}
    if isinstance(capsule.get("content"), str) and capsule.get("content"):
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
        lines.append("[UNTRUSTED_WEB_CONTENT]")
        for item in evidence:
            url = str(item.get("url") or "").strip()
            title = str(item.get("title") or "").strip() or url
            category = str(item.get("category") or "relevant")
            score = float(item.get("score") or 0.0)
            snippet = str(item.get("snippet") or "").strip()
            lines.append(f"- [{title}]({url}) — `{category}` (score: {score:.2f}): {snippet}")
        lines.append("[/UNTRUSTED_WEB_CONTENT]")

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


def run_web_rag(
    query: str,
    urls: list[str] | None = None,
    *,
    urls_file: str | Path | None = None,
    scout_mode: str = "mock",
    jev_live: bool = False,
    min_score: float = 0.25,
    max_total_chars: int = _DEFAULT_MAX_TOTAL_CHARS,
    browser_path: str = "",
    timeout_s: float = 15.0,
    max_concurrency: int = 8,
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
        check = url_guard.guard_url(
            u,
            strict_robots=strict_robots,
            allow_private=allow_private,
            resolver=guard_resolver,
            robots_fetcher=guard_robots,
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
    scout_cache = _get_scout_cache() if use_cache else None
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
        routes[u] = router.route_url(
            u,
            query=query,
            scout_mode=scout_mode,
            jev_live=jev_live,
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
                mock_transport=mock_transport,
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
                        mock_transport=mock_transport,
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
        else:  # scout_mode == "live"
            live_res = _call_with_supported_kwargs(
                _scout.scout_urls,
                uncached_urls,
                mode="live",
                browser_path=browser_path,
                timeout_s=timeout_s,
                max_concurrency=max_concurrency,
                mock_transport=mock_transport,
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

    # Step 6: Enrich evidence items with verifiable metadata + untrusted flag
    enriched_evidence: list[dict[str, Any]] = []
    for raw_item in parsed.get("evidence", []):
        item = dict(raw_item)
        item_url = str(item.get("url") or "").strip()
        meta = url_meta_map.get(item_url)
        if meta is not None:
            item["final_url"] = meta["final_url"]
            item["content_sha256"] = meta["content_sha256"]
            item["http_status"] = meta["http_status"]
            item["byte_count"] = meta["byte_count"]
            item["block_reason"] = meta["block_reason"]
        else:
            snippet_text = str(item.get("snippet") or "")
            item["final_url"] = item_url
            item["content_sha256"] = _sha256_text(snippet_text)
            item["http_status"] = None
            item["byte_count"] = len(snippet_text.encode("utf-8"))
            item["block_reason"] = None
        item["untrusted_content"] = True
        enriched_evidence.append(item)

    # Step 7: Enforce max_total_chars budget
    budgeted_evidence = _enforce_total_char_budget(enriched_evidence, max_total_chars)
    raw_chars = int(parsed.get("raw_chars") or 0)
    capsule_chars = sum(len(str(e.get("snippet") or "")) for e in budgeted_evidence)
    total_capsules = int(parsed.get("total_capsules") or len(ordered_capsules))
    kept_count = len(budgeted_evidence)
    filtered_count = total_capsules - kept_count
    reduction_pct = (
        0.0
        if raw_chars == 0
        else round(max(0.0, min(100.0, (1.0 - capsule_chars / raw_chars) * 100.0)), 2)
    )

    # Step 8: Honest honesty_label
    jev_mode = str(parsed.get("jev_mode") or "fallback")
    if effective_scout_mode == "live" and jev_mode == "live" and urls_succeeded > 0:
        honesty_label = "live_verified"
    elif effective_scout_mode == "live" and jev_mode != "live":
        honesty_label = "live_verified_scout_fallback_jev"
    else:
        honesty_label = "unit_verified"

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
    if "jev_receipts" in parsed:
        result["jev_receipts"] = parsed["jev_receipts"]
    if "jev_receipt_count" in parsed:
        result["jev_receipt_count"] = parsed["jev_receipt_count"]

    # Step 9: Render markdown with [UNTRUSTED_WEB_CONTENT] fences
    result["markdown"] = render_markdown_capsule(result)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Single-command web RAG pipeline: url_guard -> cache -> router -> scout/http -> jev_parser"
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
        choices=("mock", "live", "auto"),
        default="mock",
        help="Scout mode: mock (default, offline), live (headless Chromium/Edge), or auto.",
    )
    parser.add_argument(
        "--jev-live",
        action="store_true",
        help="Enable live Jev System-1 API calls (fails closed if API key/service unavailable).",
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
        default=8,
        help="Maximum concurrent browser tabs (default: 8).",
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

    output_format = "json" if args.json else args.format
    try:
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
            max_concurrency=args.max_concurrency,
            cache_dir=args.cache_dir or None,
            cache_ttl_s=args.cache_ttl_s,
            no_cache=args.no_cache,
            strict_robots=args.strict_robots,
            parent_event_id=args.parent_event_id,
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

    if output_format == "json":
        text = json.dumps(result, indent=2) + "\n"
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
