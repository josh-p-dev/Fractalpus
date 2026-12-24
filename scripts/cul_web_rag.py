#!/usr/bin/env python3
"""Single-command web RAG pipeline chaining cul_research_scout -> cul_jev_parser.

Zero ``sys.path`` mutations; loads sibling modules via ``_sibling_loader``.
Defaults to deterministic offline/mock mode so it runs without a browser or
network connection and emits a compact ``/research-plan``-ready Markdown
evidence capsule.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import importlib.util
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


def _adapt_scout_capsule(capsule: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a ``cul_research_scout`` capsule into ``cul_jev_parser`` input."""
    url = str(capsule.get("url") or "").strip()
    title = str(capsule.get("title") or "").strip()

    if isinstance(capsule.get("html"), str) and capsule.get("html"):
        return {"url": url, "title": title, "html": capsule["html"]}
    if isinstance(capsule.get("text"), str) and capsule.get("text"):
        return {"url": url, "title": title, "text": capsule["text"]}
    if isinstance(capsule.get("content"), str) and capsule.get("content"):
        return {"url": url, "title": title, "content": capsule["content"]}

    parts: list[str] = []
    for key in ("headings", "text_blocks", "code_blocks"):
        items = capsule.get(key)
        if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
            for item in items:
                cleaned = str(item).strip()
                if cleaned:
                    parts.append(cleaned)
    return {"url": url, "title": title, "text": " ".join(parts)}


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
        for item in evidence:
            url = str(item.get("url") or "").strip()
            title = str(item.get("title") or "").strip() or url
            category = str(item.get("category") or "relevant")
            score = float(item.get("score") or 0.0)
            snippet = str(item.get("snippet") or "").strip()
            lines.append(f"- [{title}]({url}) — `{category}` (score: {score:.2f}): {snippet}")

    return "\n".join(lines) + "\n"


def run_web_rag(
    query: str,
    urls: list[str] | None = None,
    *,
    urls_file: str | Path | None = None,
    scout_mode: str = "mock",
    jev_live: bool = False,
    min_score: float = 0.25,
    browser_path: str = "",
    timeout_s: float = 15.0,
    max_concurrency: int = 8,
    mock_transport: Any = None,
    jev_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run ``cul_research_scout`` followed by ``cul_jev_parser`` and return a capsule."""
    target_urls = _scout.load_urls(urls=urls, urls_file=urls_file)
    scout_result = _scout.scout_urls(
        target_urls,
        mode=scout_mode,
        browser_path=browser_path,
        timeout_s=timeout_s,
        max_concurrency=max_concurrency,
        mock_transport=mock_transport,
    )
    adapted = [_adapt_scout_capsule(c) for c in scout_result.get("capsules", [])]
    parsed = _jev.parse_capsules(
        adapted,
        query,
        live=jev_live,
        min_score=min_score,
        jev_fn=jev_fn,
    )

    effective_scout_mode = str(scout_result.get("mode") or scout_mode)
    honesty_label = (
        "live_verified"
        if (effective_scout_mode == "live" and int(scout_result.get("urls_succeeded") or 0) > 0)
        else "unit_verified"
    )

    result: dict[str, Any] = {
        "tool": "cul_web_rag",
        "query": query,
        "honesty_label": honesty_label,
        "scout_mode": effective_scout_mode,
        "jev_mode": parsed["jev_mode"],
        "cache_hit": bool(parsed.get("cache_hit", False)),
        "raw_chars": parsed["raw_chars"],
        "capsule_chars": parsed["capsule_chars"],
        "reduction_pct": parsed["reduction_pct"],
        "total_capsules": parsed["total_capsules"],
        "kept_count": parsed["kept_count"],
        "filtered_count": parsed["filtered_count"],
        "urls_requested": scout_result["urls_requested"],
        "urls_succeeded": scout_result["urls_succeeded"],
        "urls_failed": scout_result["urls_failed"],
        "evidence": parsed["evidence"],
    }
    result["markdown"] = render_markdown_capsule(result)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Single-command web RAG pipeline: cul_research_scout -> cul_jev_parser"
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
        help="Enable live Jev System-1 API calls (defaults to offline fallback).",
    )
    parser.add_argument(
        "--min-score",
        type=float,
        default=0.25,
        help="Minimum relevance score to retain evidence (default: 0.25).",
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
    args = parser.parse_args(argv)

    result = run_web_rag(
        args.query,
        urls=args.urls,
        urls_file=args.urls_file,
        scout_mode=args.scout_mode,
        jev_live=args.jev_live,
        min_score=args.min_score,
        browser_path=args.browser_path,
        timeout_s=args.timeout,
        max_concurrency=args.max_concurrency,
    )
    output_format = "json" if args.json else args.format
    if output_format == "json":
        text = json.dumps(result, indent=2) + "\n"
    else:
        text = result["markdown"]

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")

    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
