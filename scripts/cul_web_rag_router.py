"""Fast URL router for CUL Web RAG choosing ``static_http`` vs ``live_cdp``.

Pure Python 3.10+ standard library + existing sibling modules loaded via
``scripts._sibling_loader``. Zero ``sys.path`` mutations.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import hashlib
import inspect
import json
from typing import Any
from urllib.parse import urlparse
import uuid

try:
    from scripts._sibling_loader import load_sibling_module as _load_sibling_module
except ImportError:
    from _sibling_loader import load_sibling_module as _load_sibling_module  # type: ignore[no-redef]

BLOCK_REASONS: frozenset[str] = frozenset(
    {
        "BLOCKED_SSRF",
        "BLOCKED_ROBOTS",
        "BLOCKED_BY_CAPTCHA",
        "AUTH_REQUIRED",
    }
)

_VALID_ROUTES: frozenset[str] = frozenset({"static_http", "live_cdp"})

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


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    """Return a deterministic SHA-256 hex digest for a JSON-serializable payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _extract_route_from_answer(answer: Any) -> str | None:
    """Extract a valid route string from a Jev answer payload."""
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

    if isinstance(candidate, str) and candidate in _VALID_ROUTES:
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

    if any(host == h or host.endswith(f".{h}") for h in _JS_APP_HOSTS):
        return ("live_cdp", "heuristic_js_app_hint")

    if any(path == hint or path.startswith(f"{hint}/") for hint in _JS_APP_PATH_HINTS):
        return ("live_cdp", "heuristic_js_app_hint")

    if path.endswith(_STATIC_SUFFIXES):
        return ("static_http", "heuristic_static_default")

    if any(host.startswith(h) if h.endswith(".") else (host == h or host.endswith(f".{h}")) for h in _STATIC_HOSTS):
        return ("static_http", "heuristic_static_default")

    if path == "/docs" or path.startswith("/docs/"):
        return ("static_http", "heuristic_static_default")

    return ("static_http", "heuristic_static_default")


def should_escalate_to_cdp(fetch_result: Mapping[str, Any]) -> bool:
    """Return True only when a static fetch yielded an unblocked SPA shell.

    Blocked fetches (any truthy ``block_reason``, including ``BLOCK_REASONS``)
    must never escalate to live CDP.
    """
    if fetch_result.get("block_reason"):
        return False
    return bool(fetch_result.get("is_spa_shell"))


def route_url(
    url: str,
    *,
    query: str = "",
    scout_mode: str = "auto",
    jev_live: bool = False,
    parent_event_id: str | None = None,
    router_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Route a URL to either ``static_http`` or ``live_cdp``.

    Parameters
    ----------
    url:
        Target URL to route.
    query:
        Optional user/search query providing context for Jev live routing.
    scout_mode:
        One of ``"auto"``, ``"live"``, or ``"mock"``.
    jev_live:
        When True in ``"auto"`` mode, invoke Jev System-1 routing and fail closed
        with ``RuntimeError`` on any error or non-``"ok"`` decision.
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

    if jev_live:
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
                    kwargs["caller_scope"] = "cul.web_rag_router"
                if "parent_event_id" in sig.parameters:
                    kwargs["parent_event_id"] = parent_event_id
                decision = ask_pack(payload, questions, **kwargs)
        except Exception as exc:
            raise RuntimeError(f"Jev live router call failed for {url_str}: {exc}") from exc

        if not (hasattr(decision, "status") and hasattr(decision, "answer")):
            raise RuntimeError("Jev live router returned invalid decision object (missing status/answer)")

        if getattr(decision, "status") != "ok":
            raise RuntimeError(f"Jev live router returned non-ok status: {getattr(decision, 'status')!r}")

        route = _extract_route_from_answer(getattr(decision, "answer"))
        if route not in _VALID_ROUTES:
            raise RuntimeError(f"Jev live router returned invalid route answer: {getattr(decision, 'answer')!r}")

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


__all__ = [
    "BLOCK_REASONS",
    "route_url",
    "should_escalate_to_cdp",
]
