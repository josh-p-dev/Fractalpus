"""Jev System-1 DOM capsule classifier, scorer, and compressor.

Pure Python 3.10+ standard library, zero external dependencies.
Reuses ``scripts/jev_gates.py`` via ``scripts/_sibling_loader.py`` without
mutating ``sys.path``. Defaults to ``live=None`` (``auto``: uses hosted
``jev-1.16.0`` when credentials or ``jev_fn`` are configured, otherwise
falls back honestly to deterministic local heuristics).
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import hashlib
from html.parser import HTMLParser
import importlib.util as _importlib_util
import inspect
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable
import uuid

try:
    from scripts._sibling_loader import (
        load_sibling_module as _load_sibling_module,
    )
except ImportError:
    try:
        from _sibling_loader import (  # type: ignore[no-redef]
            load_sibling_module as _load_sibling_module,
        )
    except ImportError:
        _sl_path = Path(__file__).resolve().parent / "_sibling_loader.py"
        _sl_spec = _importlib_util.spec_from_file_location("scripts._sibling_loader", _sl_path)
        if _sl_spec is None or _sl_spec.loader is None:
            raise ImportError(f"Unable to load _sibling_loader from {_sl_path}")
        _sl_mod = _importlib_util.module_from_spec(_sl_spec)
        sys.modules.setdefault("scripts._sibling_loader", _sl_mod)
        _sl_spec.loader.exec_module(_sl_mod)
        _load_sibling_module = _sl_mod.load_sibling_module

try:
    from scripts import jev_gates
except ImportError:
    try:
        import jev_gates  # type: ignore[no-redef]
    except ImportError:
        jev_gates = _load_sibling_module("jev_gates")  # type: ignore[assignment]

VALID_CATEGORIES: tuple[str, ...] = (
    "relevant",
    "prior_art",
    "benchmark",
    "risk",
    "boilerplate",
)

_CATEGORY_CRITERIA: dict[str, str] = {
    "relevant": "Directly answers or adds substantive evidence for the research query.",
    "prior_art": "References existing tools, papers, RFCs, repositories, or implementations.",
    "benchmark": "Contains quantitative metrics, latency, throughput, accuracy, or eval results.",
    "risk": "Highlights security issues, CVEs, deprecations, breaking changes, or failure modes.",
    "boilerplate": "Cookie banners, navigation chrome, login walls, legal footers, or unrelated filler.",
}

_SCORE_CRITERIA: list[str] = [
    "Irrelevant or pure boilerplate (0.0).",
    "Weakly related context (0.25).",
    "Moderately relevant supporting detail (0.5).",
    "Strongly relevant evidence (0.75).",
    "Critical primary evidence directly addressing the query (1.0).",
]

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


def _canonical_input_sha256(payload: Mapping[str, Any], questions: Sequence[Mapping[str, Any]]) -> str:
    canonical = json.dumps(
        {"payload": payload, "questions": questions},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _normalize_capsule(capsule: Any) -> dict[str, Any]:
    """Normalize a raw DOM capsule (dict, mapping, or string) into canonical fields."""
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
            text = _strip_html(raw_content) if "<" in raw_content and ">" in raw_content else _WS_RE.sub(" ", raw_content).strip()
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


def _tokenize(text: str) -> set[str]:
    return set(_WORD_RE.findall(text.lower()))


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


def _offline_classify(
    *,
    title: str,
    text: str,
    url: str,
    query: str,
) -> tuple[str, float]:
    """Deterministic offline heuristic classifier across all 5 categories."""
    combined = f"{title} {text} {url}".lower().strip()
    if not combined:
        return "boilerplate", 0.0

    query_tokens = _tokenize(query)
    doc_tokens = _tokenize(combined)
    overlap = (len(query_tokens & doc_tokens) / len(query_tokens)) if query_tokens else 0.3

    bp_hits = sum(1 for t in _BOILERPLATE_TERMS if t in combined)
    if bp_hits >= 1 and overlap < 0.5:
        return "boilerplate", round(min(0.15, 0.05 + 0.02 * bp_hits), 4)

    bm_hits = sum(1 for t in _BENCHMARK_TERMS if t in combined)
    rk_hits = sum(1 for t in _RISK_TERMS if t in combined)
    pa_hits = sum(1 for t in _PRIOR_ART_TERMS if t in combined)

    if bm_hits >= 2 or (bm_hits >= 1 and rk_hits == 0 and pa_hits == 0):
        score = min(1.0, max(0.35, 0.4 + 0.4 * overlap + 0.05 * bm_hits))
        return "benchmark", round(score, 4)
    if rk_hits >= 1 and rk_hits >= pa_hits:
        score = min(1.0, max(0.35, 0.4 + 0.4 * overlap + 0.05 * rk_hits))
        return "risk", round(score, 4)
    if pa_hits >= 1:
        score = min(1.0, max(0.35, 0.4 + 0.4 * overlap + 0.05 * pa_hits))
        return "prior_art", round(score, 4)

    score = min(1.0, round(0.2 + 0.75 * overlap, 4))
    return "relevant", score


def _extract_choice(raw: Any) -> str:
    val: Any = raw
    if isinstance(raw, Mapping):
        for key in ("choice", "value", "answer", "label", "selected"):
            if key in raw:
                val = raw[key]
                break
    s = str(val or "").strip().lower()
    return s if s in VALID_CATEGORIES else "relevant"


def _extract_score(raw: Any) -> float:
    val: Any = raw
    if isinstance(raw, Mapping):
        for key in ("score", "value", "answer", "raw"):
            if key in raw:
                val = raw[key]
                break
    try:
        num = float(val)
    except (TypeError, ValueError):
        return 0.0
    if num > 1.0:
        if num <= 4.0:
            num = num / 4.0
        elif num <= 10.0:
            num = num / 10.0
        else:
            num = num / 100.0
    return round(max(0.0, min(1.0, num)), 4)


def _call_jev_live(
    *,
    query: str,
    url: str,
    title: str,
    snippet: str,
    jev_fn: Callable[..., Any] | None,
    parent_event_id: str | None = None,
) -> tuple[str, float, bool, dict[str, Any]]:
    questions = [
        jev_gates.choice_question(
            "category",
            f"Classify this DOM capsule for the research query: {query}",
            _CATEGORY_CRITERIA,
        ),
        jev_gates.score_question(
            "relevance_score",
            f"Score how useful this DOM capsule is for the research query: {query}",
            _SCORE_CRITERIA,
        ),
    ]
    payload = {
        "query": query,
        "url": url,
        "title": title,
        "snippet": snippet,
    }
    if jev_fn is not None:
        raw_response = jev_fn(payload, questions)
    else:
        adapter = getattr(jev_gates, "jev_adapter", None)
        if adapter is None:
            try:
                adapter = _load_sibling_module("jev_adapter")
            except Exception as exc:
                raise RuntimeError("jev_adapter is unavailable") from exc
        if adapter is None:
            raise RuntimeError("jev_adapter is unavailable")
        ask_pack = getattr(adapter, "ask_pack", None)
        if not callable(ask_pack):
            raise RuntimeError("jev_adapter.ask_pack is unavailable")
        sig = inspect.signature(ask_pack)
        kwargs: dict[str, Any] = {}
        if "caller_scope" in sig.parameters:
            kwargs["caller_scope"] = "ghost_hands.jev_parser"
        if "parent_event_id" in sig.parameters:
            kwargs["parent_event_id"] = parent_event_id
        raw_response = ask_pack(payload, questions, **kwargs)

    decision_obj: Any = None
    decision_cache_hit = False
    if hasattr(raw_response, "answer") and hasattr(raw_response, "status"):
        decision_obj = raw_response
        status = getattr(raw_response, "status")
        if status != "ok":
            raise RuntimeError(f"Jev decision status is {status!r}")
        decision_cache_hit = bool(getattr(raw_response, "cache_hit", False))
        raw_response = getattr(raw_response, "answer")

    if not isinstance(raw_response, Mapping):
        raise RuntimeError("Invalid Jev response envelope")
    answers = jev_gates._extract_answer_map(raw_response)
    if not answers:
        raise RuntimeError("Empty Jev answer map")

    category = _extract_choice(answers.get("category"))
    score = _extract_score(answers.get("relevance_score"))
    meta = raw_response.get("meta")
    cache_hit = bool(
        decision_cache_hit
        or raw_response.get("cache_hit", False)
        or (isinstance(meta, Mapping) and meta.get("cache_hit", False))
    )

    call_id_raw = getattr(decision_obj, "call_id", None) if decision_obj is not None else raw_response.get("call_id")
    call_id = str(call_id_raw) if call_id_raw else str(uuid.uuid4())

    input_sha_raw = (
        getattr(decision_obj, "input_sha256", None)
        if decision_obj is not None
        else raw_response.get("input_sha256")
    )
    input_sha256 = str(input_sha_raw) if input_sha_raw else _canonical_input_sha256(payload, questions)

    latency_raw = (
        getattr(decision_obj, "latency_ms", 0.0)
        if decision_obj is not None
        else raw_response.get("latency_ms", 0.0)
    )
    cost_raw = (
        getattr(decision_obj, "cost_usd_est", 0.0)
        if decision_obj is not None
        else raw_response.get("cost_usd_est", 0.0)
    )

    receipt: dict[str, Any] = {
        "call_id": call_id,
        "modality": "text",
        "input_sha256": input_sha256,
        "latency_ms": float(latency_raw or 0.0),
        "cost_usd_est": float(cost_raw or 0.0),
        "parent_event_id": parent_event_id,
    }
    return category, score, cache_hit, receipt


def _resolve_live_mode(
    live: bool | None,
    *,
    jev_fn: Callable[..., Any] | None = None,
) -> bool:
    """Resolve ``live=None`` (``auto``) cleanly based on override or credentials."""
    if live is not None:
        return bool(live)
    if jev_fn is not None:
        return True
    return bool(os.environ.get("JEV_API_KEY") or os.environ.get("TYPESAFE_API_KEY"))


def classify_capsule(
    capsule: Any,
    query: str,
    *,
    live: bool | None = None,
    jev_fn: Callable[..., Any] | None = None,
    parent_event_id: str | None = None,
) -> dict[str, Any]:
    """Classify and score a single DOM capsule against ``query``."""
    norm = _normalize_capsule(capsule)
    snippet = _make_snippet(norm["text"], query)
    jev_mode = "fallback"
    cache_hit = False
    jev_receipt: dict[str, Any] | None = None
    explicit_live = live is True
    effective_live = _resolve_live_mode(live, jev_fn=jev_fn)

    if effective_live:
        try:
            category, score, cache_hit, jev_receipt = _call_jev_live(
                query=query,
                url=norm["url"],
                title=norm["title"],
                snippet=snippet,
                jev_fn=jev_fn,
                parent_event_id=parent_event_id,
            )
            jev_mode = "live"
        except RuntimeError:
            if explicit_live:
                raise
            category, score = _offline_classify(
                title=norm["title"],
                text=norm["text"],
                url=norm["url"],
                query=query,
            )
            jev_mode = "fallback"
        except Exception as exc:
            if explicit_live:
                raise RuntimeError(f"Live Jev classification failed: {exc}") from exc
            category, score = _offline_classify(
                title=norm["title"],
                text=norm["text"],
                url=norm["url"],
                query=query,
            )
            jev_mode = "fallback"
    else:
        category, score = _offline_classify(
            title=norm["title"],
            text=norm["text"],
            url=norm["url"],
            query=query,
        )

    return {
        "url": norm["url"],
        "title": norm["title"],
        "category": category,
        "score": score,
        "snippet": snippet,
        "raw_chars": norm["raw_chars"],
        "capsule_chars": len(snippet),
        "jev_mode": jev_mode,
        "cache_hit": cache_hit,
        "jev_receipt": jev_receipt,
    }


def parse_capsules(
    capsules: Sequence[Any],
    query: str,
    *,
    live: bool | None = None,
    min_score: float = 0.25,
    jev_fn: Callable[..., Any] | None = None,
    parent_event_id: str | None = None,
) -> dict[str, Any]:
    """Classify, score, filter, and compress a sequence of DOM capsules."""
    total_capsules = len(capsules)
    raw_chars = 0
    capsule_chars = 0
    evidence: list[dict[str, Any]] = []
    jev_receipts: list[dict[str, Any]] = []
    live_count = 0
    fallback_count = 0
    any_cache_hit = False

    for item in capsules:
        result = classify_capsule(
            item,
            query,
            live=live,
            jev_fn=jev_fn,
            parent_event_id=parent_event_id,
        )
        raw_chars += int(result["raw_chars"])
        if result["jev_mode"] == "live":
            live_count += 1
        else:
            fallback_count += 1
        item_cache_hit = bool(result.get("cache_hit", False))
        if item_cache_hit:
            any_cache_hit = True
        receipt = result.get("jev_receipt")
        if receipt is not None:
            jev_receipts.append(receipt)
        if result["category"] == "boilerplate" or result["score"] < min_score:
            continue
        compact = {
            "url": result["url"],
            "title": result["title"],
            "category": result["category"],
            "score": result["score"],
            "snippet": result["snippet"],
            "raw_chars": result["raw_chars"],
            "capsule_chars": result["capsule_chars"],
            "jev_mode": result["jev_mode"],
            "cache_hit": item_cache_hit,
            "jev_receipt": receipt,
        }
        capsule_chars += compact["capsule_chars"]
        evidence.append(compact)

    if total_capsules > 0 and live_count == total_capsules:
        batch_jev_mode = "live"
    elif live_count > 0 and fallback_count > 0:
        batch_jev_mode = "partial"
    else:
        batch_jev_mode = "fallback"

    if raw_chars == 0:
        reduction_pct = 0.0
    else:
        reduction_pct = round(max(0.0, min(100.0, (1.0 - capsule_chars / raw_chars) * 100.0)), 2)

    kept_count = len(evidence)
    return {
        "query": query,
        "jev_mode": batch_jev_mode,
        "cache_hit": any_cache_hit,
        "raw_chars": raw_chars,
        "capsule_chars": capsule_chars,
        "reduction_pct": reduction_pct,
        "total_capsules": total_capsules,
        "kept_count": kept_count,
        "filtered_count": total_capsules - kept_count,
        "jev_receipts": jev_receipts,
        "jev_receipt_count": len(jev_receipts),
        "evidence": evidence,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Classify, score, and compress DOM capsules using Jev System-1."
    )
    parser.add_argument("--query", required=True, help="Research query to score capsules against.")
    parser.add_argument(
        "--input",
        default="-",
        help="Path to JSON file containing a list of capsules, or '-' for stdin.",
    )
    parser.add_argument(
        "--live",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable/disable live Jev API calls (default: auto based on credentials).",
    )
    parser.add_argument(
        "--min-score",
        type=float,
        default=0.25,
        help="Minimum relevance score to keep a capsule (default: 0.25).",
    )
    parser.add_argument(
        "--parent-event-id",
        default=None,
        help="Optional parent event identifier propagated into Jev receipts.",
    )
    args = parser.parse_args(argv)

    if args.input == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(args.input).read_text(encoding="utf-8")
    payload_in = json.loads(raw) if raw.strip() else []
    if isinstance(payload_in, dict) and isinstance(payload_in.get("capsules"), list):
        capsules = payload_in["capsules"]
    elif isinstance(payload_in, list):
        capsules = payload_in
    else:
        raise ValueError("Input JSON must be a list of DOM capsules or a dict with a 'capsules' list.")

    try:
        result = parse_capsules(
            capsules,
            args.query,
            live=args.live,
            min_score=args.min_score,
            parent_event_id=args.parent_event_id,
        )
    except Exception as exc:
        if args.live is True:
            err_payload = {
                "status": "error",
                "error": str(exc),
                "jev_mode": "error",
            }
            sys.stdout.write(json.dumps(err_payload, indent=2) + "\n")
            return 2
        raise
    sys.stdout.write(json.dumps(result, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
