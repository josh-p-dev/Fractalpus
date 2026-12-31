"""Zero-ceremony, wheel-safe 16-32+ tab Ghost Hands SOTA Research Swarm.

CLI usage::

    python -B -m fractalpus.research_swarm --topic "your query" --urls https://example.com
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Mapping, Sequence
from html.parser import HTMLParser
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import sys
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from fractalpus.ghost_hands.orchestrator import compute_headroom_budget as probe_live_host_headroom
from fractalpus.ghost_hands.safety_walls import fence_untrusted_web_content

# Legacy web_swarm symbols retired in ghost_hands 8-module core reset.
DEFAULT_DOMAIN_MIN_INTERVALS_S: dict[str, float] = {}
DEFAULT_EST_RAM_PER_TAB_MB: float = 180.0
DEFAULT_MAX_429_RETRIES: int = 3
DEFAULT_MAX_PER_DOMAIN: int = 3
DEFAULT_MIN_FREE_RAM_MB: float = 512.0
DEFAULT_SWARM_TABS: int = 4
DomainRateLimiter: Any = None
STATUS_BLOCKED = "blocked"
STATUS_ERROR = "error"
STATUS_HUMAN_HANDOFF_REQUIRED = "human_handoff_required"
STATUS_OK = "ok"
STATUS_TIMEOUT = "timeout"
TabActionStep: Any = Any
TabTaskSpec: Any = Any
_fallback_detect_human_handoff: Any = None
_parse_retry_after_seconds: Any = None


class WebSwarmOrchestrator:
    """Placeholder shim for retired legacy ``web_swarm.WebSwarmOrchestrator``."""

    async def research_async(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"ok": False, "status": STATUS_ERROR, "error": "legacy web_swarm retired"}
from fractalpus.research.bitemporal_pyramid import (
    DEFAULT_PYRAMID_PATH,
    refresh_pyramid,
)
from fractalpus.research.content_extractor import (
    DEFAULT_JEV_BATCH_CHAR_BUDGET,
    allocate_dynamic_excerpts,
    extract_main_content,
)

_ORIG_RESEARCH_ASYNC = WebSwarmOrchestrator.research_async
from fractalpus.smartscripts.jev_s1_adapter import (
    BudgetLedger,
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    InsufficientBudgetError,
    ask_s1_pack,
    estimate_hosted_jev_cost_usd,
)

SCHEMA_VERSION = "1.0"
DEFAULT_BUDGET_USD = 0.25
DEFAULT_CAPTURES_DIR = ".ops/captures/research_swarm"
DEFAULT_HTTP_TIMEOUT_S = 20.0
DEFAULT_EXCERPT_CHARS = 400
DEFAULT_USER_AGENT = "Fractalpus-ResearchSwarm/1.0 (+hosted-research)"

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})
_CLOUD_METADATA_HOSTS: frozenset[str] = frozenset(
    {
        "metadata.google.internal",
        "metadata.azure.internal",
        "metadata.goog",
        "metadata",
    }
)
_CLOUD_METADATA_IPS: frozenset[str] = frozenset(
    {
        "169.254.169.254",
        "100.100.100.200",
        "fd00:ec2::254",
    }
)
_IGNORED_HTML_TAGS: frozenset[str] = frozenset({"script", "style", "noscript"})


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", (value or "").strip().lower()).strip("-")
    return slug[:64] or "research-swarm"


def compute_dynamic_headroom() -> dict[str, Any]:
    """Compute unbounded RAM-adaptive fan-out from live host headroom.

    No static tab cap is imposed; concurrency scales with available physical RAM.
    """
    raw = probe_live_host_headroom()
    avail_bytes = raw.get("ram_available_bytes")
    total_bytes = raw.get("ram_total_bytes")
    cpu_count = raw.get("cpu_count")
    avail_mb: int | None = None
    usable_mb: int | None = None
    est_tabs: int | None = None

    if isinstance(avail_bytes, (int, float)) and avail_bytes >= 0:
        avail_mb = int(avail_bytes // (1024 * 1024))
        usable_mb = max(0, avail_mb - DEFAULT_MIN_FREE_RAM_MB)
        est_tabs = max(1, usable_mb // DEFAULT_EST_RAM_PER_TAB_MB)

    return {
        "policy": "unbounded_ram_adaptive",
        "default_swarm_tabs": DEFAULT_SWARM_TABS,
        "cpu_count": cpu_count,
        "ram_total_bytes": total_bytes,
        "ram_available_bytes": avail_bytes,
        "ram_available_mb": avail_mb,
        "min_free_ram_mb": DEFAULT_MIN_FREE_RAM_MB,
        "est_ram_per_tab_mb": DEFAULT_EST_RAM_PER_TAB_MB,
        "usable_ram_mb": usable_mb,
        "recommended_parallel_tabs": est_tabs,
        "platform": raw.get("platform"),
    }


def _is_loopback_host(host: str) -> bool:
    norm = (host or "").strip().lower().strip("[]").rstrip(".")
    if norm in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(norm).is_loopback
    except ValueError:
        return False


def _validate_url_origin(
    url: str,
    *,
    allow_public_https: bool,
    allow_loopback: bool,
) -> tuple[bool, str]:
    """Validate URL against SSRF, cloud-metadata, and loopback/HTTPS policy."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError as exc:
        return False, f"invalid_url: {exc}"

    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False, "missing_host"

    if host in _CLOUD_METADATA_HOSTS or host in _CLOUD_METADATA_IPS:
        return False, f"blocked_cloud_metadata_host:{host}"

    if scheme not in ("http", "https"):
        return False, f"unsupported_scheme:{scheme}"

    is_loopback = _is_loopback_host(host)
    if is_loopback:
        if not allow_loopback:
            return False, "loopback_disallowed"
        return True, ""

    if scheme == "https" and not allow_public_https:
        return False, "public_https_disallowed"
    if scheme == "http":
        return False, "non_loopback_http_disallowed"

    # Check literal IP addresses for cloud metadata / private / link-local ranges.
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if str(ip_obj) in _CLOUD_METADATA_IPS:
            return False, f"blocked_cloud_metadata_ip:{ip_obj}"
        if ip_obj.is_private or ip_obj.is_link_local or ip_obj.is_reserved or ip_obj.is_multicast:
            return False, f"blocked_private_or_reserved_ip:{ip_obj}"
        return True, ""

    # Best-effort DNS check for metadata / private IPs on non-loopback hostnames.
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return True, ""

    for info in infos:
        addr = info[4][0]
        try:
            resolved_ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if str(resolved_ip) in _CLOUD_METADATA_IPS:
            return False, f"blocked_cloud_metadata_ip:{resolved_ip}"
        if resolved_ip.is_loopback and not allow_loopback:
            return False, f"blocked_dns_loopback:{resolved_ip}"
        if (
            resolved_ip.is_private
            or resolved_ip.is_link_local
            or resolved_ip.is_reserved
            or resolved_ip.is_multicast
        ) and not (resolved_ip.is_loopback and allow_loopback):
            return False, f"blocked_private_or_reserved_ip:{resolved_ip}"

    return True, ""


class _SimpleHTMLTextExtractor(HTMLParser):
    """Stdlib HTML-to-text extractor skipping script, style, and noscript."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self._title_parts: list[str] = []
        self._text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in _IGNORED_HTML_TAGS:
            self._skip_depth += 1
        elif low == "title" and self._skip_depth == 0:
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in _IGNORED_HTML_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif low == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        cleaned = " ".join(data.split())
        if not cleaned:
            return
        if self._in_title:
            self._title_parts.append(cleaned)
        self._text_parts.append(cleaned)

    def extracted(self) -> tuple[str, str]:
        return " ".join(self._title_parts).strip(), " ".join(self._text_parts).strip()


def _extract_html_title_and_text(raw_html: str) -> tuple[str, str]:
    parser = _SimpleHTMLTextExtractor()
    try:
        parser.feed(raw_html)
        parser.close()
    except Exception:
        pass
    return parser.extracted()


def _sync_http_get(url: str, timeout_s: float) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": DEFAULT_USER_AGENT},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status_code = int(getattr(resp, "status", 200))
            headers = dict(resp.headers.items()) if resp.headers else {}
            content_type = str(headers.get("Content-Type", headers.get("content-type", "")))
            body_bytes = resp.read()
            return {
                "status_code": status_code,
                "headers": headers,
                "content_type": content_type,
                "body": body_bytes.decode("utf-8", errors="replace"),
                "final_url": str(resp.geturl() or url),
            }
    except urllib.error.HTTPError as exc:
        headers = dict(exc.headers.items()) if exc.headers else {}
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return {
            "status_code": int(exc.code),
            "headers": headers,
            "content_type": str(headers.get("Content-Type", headers.get("content-type", ""))),
            "body": body,
            "final_url": url,
            "error": str(exc),
        }


def _header_value_ci(headers: Mapping[str, Any], name: str) -> str | None:
    needle = name.lower()
    for key, val in headers.items():
        if str(key).strip().lower() == needle and val is not None:
            return str(val).strip()
    return None


async def _fetch_single_url_http(
    url: str,
    *,
    limiter: DomainRateLimiter,
    domain_semaphores: dict[str, asyncio.Semaphore],
    max_per_domain: int,
    allow_public_https: bool,
    allow_loopback: bool,
    retry_after_events: list[dict[str, Any]],
    timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
) -> dict[str, Any]:
    allowed, block_reason = _validate_url_origin(
        url,
        allow_public_https=allow_public_https,
        allow_loopback=allow_loopback,
    )
    if not allowed:
        return {
            "url": url,
            "status": STATUS_BLOCKED,
            "status_code": None,
            "title": "",
            "excerpt": "",
            "fenced_excerpt": "",
            "error": block_reason,
            "handoff": None,
            "attempts": 0,
        }

    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    sem = domain_semaphores.setdefault(host, asyncio.Semaphore(max(1, int(max_per_domain))))

    async with sem:
        for attempt in range(DEFAULT_MAX_429_RETRIES + 1):
            await limiter.wait_turn(host)
            try:
                resp = await asyncio.to_thread(_sync_http_get, url, timeout_s)
            except TimeoutError as exc:
                return {
                    "url": url,
                    "status": STATUS_TIMEOUT,
                    "status_code": None,
                    "title": "",
                    "excerpt": "",
                    "fenced_excerpt": "",
                    "error": f"timeout: {exc}",
                    "handoff": None,
                    "attempts": attempt + 1,
                }
            except Exception as exc:
                return {
                    "url": url,
                    "status": STATUS_ERROR,
                    "status_code": None,
                    "title": "",
                    "excerpt": "",
                    "fenced_excerpt": "",
                    "error": f"{type(exc).__name__}: {exc}",
                    "handoff": None,
                    "attempts": attempt + 1,
                }

            status_code = int(resp.get("status_code") or 0)
            headers = resp.get("headers") or {}
            body = str(resp.get("body") or "")
            content_type = str(resp.get("content_type") or "").lower()

            if status_code == 429:
                raw_ra = _header_value_ci(headers, "Retry-After")
                retry_after_s = _parse_retry_after_seconds(raw_ra)
                wait_s = retry_after_s if retry_after_s is not None else 0.0
                retry_after_events.append(
                    {
                        "url": url,
                        "status_code": 429,
                        "retry_after_s": wait_s,
                        "attempt": attempt + 1,
                    }
                )
                if attempt < DEFAULT_MAX_429_RETRIES:
                    if wait_s > 0.0:
                        await asyncio.sleep(wait_s)
                    continue
                return {
                    "url": url,
                    "status": STATUS_ERROR,
                    "status_code": 429,
                    "title": "",
                    "excerpt": "",
                    "fenced_excerpt": "",
                    "error": "rate_limited_429_exhausted",
                    "handoff": None,
                    "attempts": attempt + 1,
                }

            extracted = extract_main_content(body, url=url)
            title = extracted.title
            text = extracted.text
            if not title and ("html" in content_type or "<title" in body[:1024].lower()):
                fallback_title, _ = _extract_html_title_and_text(body)
                title = fallback_title

            handoff_sig = _fallback_detect_human_handoff(
                url=url,
                title=title,
                html=body,
                text=text,
                status_code=status_code,
            )
            if handoff_sig.required:
                return {
                    "url": url,
                    "status": STATUS_HUMAN_HANDOFF_REQUIRED,
                    "status_code": status_code,
                    "title": title,
                    "full_text": text,
                    "extractor_kind": extracted.extractor_kind,
                    "raw_chars": extracted.raw_chars,
                    "extracted_chars": extracted.extracted_chars,
                    "nav_chrome_ratio": extracted.nav_chrome_ratio,
                    "metadata": extracted.metadata,
                    "excerpt": text[:DEFAULT_EXCERPT_CHARS],
                    "fenced_excerpt": fence_untrusted_web_content(
                        text[:DEFAULT_EXCERPT_CHARS],
                        url=url,
                        title=title,
                    ),
                    "error": handoff_sig.reason,
                    "handoff": handoff_sig.to_dict(),
                    "attempts": attempt + 1,
                }

            if status_code >= 400:
                return {
                    "url": url,
                    "status": STATUS_ERROR,
                    "status_code": status_code,
                    "title": title,
                    "full_text": text,
                    "extractor_kind": extracted.extractor_kind,
                    "raw_chars": extracted.raw_chars,
                    "extracted_chars": extracted.extracted_chars,
                    "nav_chrome_ratio": extracted.nav_chrome_ratio,
                    "metadata": extracted.metadata,
                    "excerpt": text[:DEFAULT_EXCERPT_CHARS],
                    "fenced_excerpt": fence_untrusted_web_content(
                        text[:DEFAULT_EXCERPT_CHARS],
                        url=url,
                        title=title,
                    ),
                    "error": f"http_{status_code}",
                    "handoff": None,
                    "attempts": attempt + 1,
                }

            excerpt = text[:DEFAULT_EXCERPT_CHARS]
            return {
                "url": url,
                "status": STATUS_OK,
                "status_code": status_code,
                "title": title,
                "full_text": text,
                "extractor_kind": extracted.extractor_kind,
                "raw_chars": extracted.raw_chars,
                "extracted_chars": extracted.extracted_chars,
                "nav_chrome_ratio": extracted.nav_chrome_ratio,
                "metadata": extracted.metadata,
                "excerpt": excerpt,
                "fenced_excerpt": fence_untrusted_web_content(excerpt, url=url, title=title),
                "error": None,
                "handoff": None,
                "attempts": attempt + 1,
            }

    return {
        "url": url,
        "status": STATUS_ERROR,
        "status_code": None,
        "title": "",
        "excerpt": "",
        "fenced_excerpt": "",
        "error": "unexpected_loop_exit",
        "handoff": None,
        "attempts": DEFAULT_MAX_429_RETRIES + 1,
    }


async def _run_http_swarm(
    urls: Sequence[str],
    *,
    max_per_domain: int,
    allow_public_https: bool,
    allow_loopback: bool,
    domain_min_intervals_s: Mapping[str, float] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    limiter = DomainRateLimiter(
        domain_min_intervals_s if domain_min_intervals_s is not None else DEFAULT_DOMAIN_MIN_INTERVALS_S
    )
    domain_semaphores: dict[str, asyncio.Semaphore] = {}
    retry_after_events: list[dict[str, Any]] = []

    tasks = [
        _fetch_single_url_http(
            url,
            limiter=limiter,
            domain_semaphores=domain_semaphores,
            max_per_domain=max_per_domain,
            allow_public_https=allow_public_https,
            allow_loopback=allow_loopback,
            retry_after_events=retry_after_events,
        )
        for url in urls
    ]
    results = await asyncio.gather(*tasks) if tasks else []
    return list(results), retry_after_events


async def _run_browser_swarm(
    urls: Sequence[str],
    *,
    topic: str,
    max_per_domain: int,
    allow_public_https: bool,
    allow_loopback: bool,
    captures_dir: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    orchestrator = WebSwarmOrchestrator(
        max_tabs=DEFAULT_SWARM_TABS,
        max_per_domain=max_per_domain,
        browser_mode="persistent_profile",
        allow_live_browser_attach=False,
        allow_public_https=allow_public_https,
        allow_loopback=allow_loopback,
        preserve_handoff_tabs=True,
    )
    is_monkeypatched = type(orchestrator).research_async is not _ORIG_RESEARCH_ASYNC
    if is_monkeypatched:
        report = await orchestrator.research_async(
            urls,
            query=topic,
            max_tabs=DEFAULT_SWARM_TABS,
            jev_distill=False,
            capture_screenshot=False,
        )
    else:
        tasks = [
            TabTaskSpec(
                tab_id=f"tab-{idx}",
                url=u,
                query=topic,
                steps=(TabActionStep(action="extract", target="dom"),),
                extract_format="dom",
            )
            for idx, u in enumerate(urls, start=1)
        ]
        report = await orchestrator.run_tasks_async(
            tasks,
            jev_distill=False,
        )
    results: list[dict[str, Any]] = []
    retry_after_events: list[dict[str, Any]] = []
    for item in getattr(report, "results", ()):
        status = str(getattr(item, "status", STATUS_ERROR))
        url = str(getattr(item, "url", ""))
        raw_title = str(getattr(item, "title", "") or "")
        raw_dom = str(
            getattr(item, "extracted_text", "")
            or getattr(item, "text", "")
            or ""
        )
        extracted = extract_main_content(raw_dom, url=url)
        title = extracted.title or raw_title
        text = extracted.text
        excerpt = text[:DEFAULT_EXCERPT_CHARS]
        handoff_obj = getattr(item, "handoff", None)
        handoff_dict = handoff_obj.to_dict() if hasattr(handoff_obj, "to_dict") else handoff_obj
        results.append(
            {
                "url": url,
                "status": status,
                "status_code": getattr(item, "status_code", None),
                "title": title,
                "full_text": text,
                "extractor_kind": extracted.extractor_kind,
                "raw_chars": extracted.raw_chars,
                "extracted_chars": extracted.extracted_chars,
                "nav_chrome_ratio": extracted.nav_chrome_ratio,
                "metadata": extracted.metadata,
                "excerpt": excerpt,
                "fenced_excerpt": fence_untrusted_web_content(excerpt, url=url, title=title),
                "error": getattr(item, "error", None),
                "handoff": handoff_dict,
                "attempts": int(getattr(item, "attempts", 1) or 1),
            }
        )
    if getattr(report, "captures_written", False):
        captures_dir.mkdir(parents=True, exist_ok=True)
    return results, retry_after_events


def _synthesize_with_jev(
    *,
    topic: str,
    results: Sequence[Mapping[str, Any]],
    budget_usd: float,
    no_jev: bool,
    ledger_db_path: Path | None = None,
) -> dict[str, Any]:
    if no_jev:
        return {
            "synthesis_mode": "deterministic_fallback",
            "jev_calls": 0,
            "jev_call_id": None,
            "jev_call_ids": [],
            "jev_fallback_reason": "disabled_by_flag",
            "estimated_cost_usd": 0.0,
            "box_a": {},
            "box_z": {},
        }

    api_key = os.environ.get("JEV_API_KEY", "").strip()
    if not api_key:
        return {
            "synthesis_mode": "deterministic_fallback",
            "jev_calls": 0,
            "jev_call_id": None,
            "jev_call_ids": [],
            "jev_fallback_reason": "missing_JEV_API_KEY",
            "estimated_cost_usd": 0.0,
            "box_a": {},
            "box_z": {},
        }

    ok_items = [r for r in results if r.get("status") == STATUS_OK]
    if not ok_items:
        return {
            "synthesis_mode": "deterministic_fallback",
            "jev_calls": 0,
            "jev_call_id": None,
            "jev_call_ids": [],
            "jev_fallback_reason": "no_ok_sources_to_synthesize",
            "estimated_cost_usd": 0.0,
            "box_a": {},
            "box_z": {},
        }

    db_path = ledger_db_path if ledger_db_path is not None else Path(".ops") / "research" / "jev_budget.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    ledger = BudgetLedger(
        db_path,
        default_cap_usd=float(budget_usd),
        seed_default_caps=False,
    )

    # Chunk all ok_items dynamically by payload character budget so no source is ever dropped.
    batch_char_budget = 12000
    batches: list[list[dict[str, Any]]] = []
    current_batch: list[dict[str, Any]] = []
    current_chars = 0
    for r in ok_items:
        entry = {
            "url": r.get("url", ""),
            "title": r.get("title", ""),
            "excerpt": r.get("fenced_excerpt", ""),
        }
        entry_chars = (
            len(str(entry["url"]))
            + len(str(entry["title"]))
            + len(str(entry["excerpt"]))
            + 32
        )
        if current_batch and (current_chars + entry_chars) > batch_char_budget:
            batches.append(current_batch)
            current_batch = []
            current_chars = 0
        current_batch.append(entry)
        current_chars += entry_chars
    if current_batch:
        batches.append(current_batch)

    questions = [
        {
            "id": "prior_art_relevance",
            "type": "score",
            "instructions": f"Score overall relevance of the gathered sources to topic: {topic}",
            "criteria": [
                "0: Off-topic; sources do not address the research topic.",
                "1: Weak relevance; mostly tangential or boilerplate snippets.",
                "2: Moderate relevance; covers some relevant papers or repositories.",
                "3: High relevance; directly covers core prior art for the topic.",
                "4: Very high relevance; authoritative primary papers and repos across the topic.",
            ],
        },
        {
            "id": "box_a_status",
            "type": "choice",
            "instructions": "Classify the strength of prior-art evidence for Box-A synthesis.",
            "criteria": {
                "strong_consensus": "Multiple authoritative primary sources converge on clear patterns and benchmarks.",
                "mixed_tradeoffs": "Sources cover relevant approaches with notable tradeoffs or open debates.",
                "thin_evidence": "Sources are sparse, mostly boilerplate, or insufficient to establish consensus.",
            },
        },
        {
            "id": "box_z_ready",
            "type": "noul",
            "instructions": "Is the gathered evidence sufficient for an actionable Box-Z recommendation?",
        },
    ]

    jev_call_ids: list[str] = []
    batch_answers: list[dict[str, Any]] = []
    total_cost_used = 0.0
    jev_calls = 0
    last_tri_state: str | None = None
    partial_error: str | None = None
    sources_synthesized = 0

    for batch_idx, batch in enumerate(batches, start=1):
        est_input_tokens = max(
            256,
            sum(len(str(s.get("excerpt", ""))) // 4 for s in batch) + 128,
        )
        batch_est_cost = float(estimate_hosted_jev_cost_usd(est_input_tokens, 64) or 0.0)
        state = {
            "topic": topic,
            "endpoint": HOSTED_JEV_ENDPOINT,
            "batch_index": batch_idx,
            "batch_count": len(batches),
            "sources": batch,
        }
        try:
            decision = ask_s1_pack(
                state,
                questions,
                model=HOSTED_JEV_MODEL_ID,
                caller_scope="research_swarm",
                budget_ledger=ledger,
                budget_scope="research_swarm",
            )
        except InsufficientBudgetError as exc:
            partial_error = f"insufficient_budget: {exc}"
            if jev_calls == 0:
                return {
                    "synthesis_mode": "deterministic_fallback",
                    "jev_calls": 0,
                    "jev_call_id": None,
                    "jev_call_ids": [],
                    "jev_fallback_reason": partial_error,
                    "estimated_cost_usd": 0.0,
                    "box_a": {},
                    "box_z": {},
                }
            break
        except Exception as exc:
            partial_error = f"jev_call_error: {type(exc).__name__}: {exc}"
            if jev_calls == 0:
                return {
                    "synthesis_mode": "deterministic_fallback",
                    "jev_calls": 0,
                    "jev_call_id": None,
                    "jev_call_ids": [],
                    "jev_fallback_reason": partial_error,
                    "estimated_cost_usd": 0.0,
                    "box_a": {},
                    "box_z": {},
                }
            break

        if decision.status not in ("ok", "OK", "completed", "answered"):
            partial_error = f"jev_status_{decision.status}:{decision.skipped_reason or ''}"
            if jev_calls == 0:
                return {
                    "synthesis_mode": "deterministic_fallback",
                    "jev_calls": 0,
                    "jev_call_id": None,
                    "jev_call_ids": [],
                    "jev_fallback_reason": partial_error,
                    "estimated_cost_usd": 0.0,
                    "box_a": {},
                    "box_z": {},
                }
            break

        jev_calls += 1
        sources_synthesized += len(batch)
        call_id_raw = getattr(decision, "call_id", None)
        if call_id_raw is not None:
            call_id_str = str(call_id_raw).strip()
            if call_id_str:
                jev_call_ids.append(call_id_str)
        batch_cost = float(
            decision.estimated_cost_usd
            if decision.estimated_cost_usd is not None
            else batch_est_cost
        )
        total_cost_used += batch_cost
        ans = (
            dict(decision.answer)
            if isinstance(decision.answer, Mapping)
            else {"raw": decision.answer}
        )
        batch_answers.append(ans)
        last_tri_state = decision.tri_state

    primary_call_id = jev_call_ids[0] if jev_call_ids else None
    box_a: dict[str, Any] = {
        "model": HOSTED_JEV_MODEL_ID,
        "answer": dict(batch_answers[-1]) if batch_answers else {},
        "tri_state": last_tri_state,
        "sources_synthesized": sources_synthesized,
        "batches": len(batch_answers),
    }
    if len(batch_answers) > 1:
        box_a["batch_answers"] = batch_answers
    box_z: dict[str, Any] = {
        "model": HOSTED_JEV_MODEL_ID,
        "pricing_basis": HOSTED_JEV_PRICING_BASIS,
        "tri_state": last_tri_state,
        "sources_synthesized": sources_synthesized,
        "batches": len(batch_answers),
    }
    return {
        "synthesis_mode": "hosted_jev",
        "jev_calls": jev_calls,
        "jev_call_id": primary_call_id,
        "jev_call_ids": jev_call_ids,
        "jev_fallback_reason": partial_error,
        "estimated_cost_usd": total_cost_used,
        "box_a": box_a,
        "box_z": box_z,
    }


def _render_prior_art_markdown(receipt: Mapping[str, Any]) -> str:
    headroom = receipt.get("headroom") or {}
    results = list(receipt.get("results") or [])
    handoffs = [r for r in results if r.get("status") == STATUS_HUMAN_HANDOFF_REQUIRED]

    extraction_stats = receipt.get("extraction_stats") or {}
    lines = [
        f"# Prior-Art Pyramid: {receipt.get('topic', '')}",
        "",
        "## Summary & Headroom Policy",
        f"- **Mode Used:** `{receipt.get('mode_used')}` (`browser_mode={receipt.get('browser_mode')}`, `allow_live_browser_attach={receipt.get('allow_live_browser_attach')}`)",
        f"- **Headroom Policy:** `{headroom.get('policy')}` (no static tab cap; `ram_available_mb={headroom.get('ram_available_mb')}`, `recommended_parallel_tabs={headroom.get('recommended_parallel_tabs')}`)",
        f"- **Per-Domain Limit:** `{receipt.get('max_per_domain')}` concurrent tabs/domain",
        f"- **Tabs:** requested={receipt.get('tabs_requested')}, succeeded={receipt.get('tabs_succeeded')}, handoff_required={receipt.get('tabs_handoff_required')}, failed={receipt.get('tabs_failed')}",
        f"- **429 Retry-After Events:** `{len(receipt.get('retry_after_events') or [])}`",
        f"- **Extraction Stats:** avg_nav_chrome_ratio=`{extraction_stats.get('avg_nav_chrome_ratio', 0.0)}`, total_raw_chars=`{extraction_stats.get('total_raw_chars', 0)}`, total_extracted_chars=`{extraction_stats.get('total_extracted_chars', 0)}`, by_extractor_kind=`{json.dumps(extraction_stats.get('by_extractor_kind', {}))}`",
        "",
        "## Tier-B Human Handoff Paused Sources",
    ]
    if handoffs:
        for h in handoffs:
            lines.append(f"- `{h.get('url')}` — `{h.get('status')}` ({h.get('error')})")
    else:
        lines.append("- None")

    lines.extend(
        [
            "",
            "## Prior-Art Claims & Tradeoffs",
            "| URL | Status | HTTP | Excerpt (Fenced) |",
            "| --- | --- | --- | --- |",
        ]
    )
    for r in results:
        url = str(r.get("url", "")).replace("|", "\\|")
        status = str(r.get("status", ""))
        code = str(r.get("status_code") if r.get("status_code") is not None else "-")
        fenced = str(r.get("fenced_excerpt") or r.get("error") or "").replace("\n", " ").replace("|", "\\|")
        lines.append(f"| {url} | `{status}` | `{code}` | {fenced} |")

    box_a = receipt.get("box_a") or {}
    box_z = receipt.get("box_z") or {}
    jev_call_ids = list(receipt.get("jev_call_ids") or [])

    lines.extend(
        [
            "",
            "## Box-A Synthesis Card",
            f"- **Synthesis Mode:** `{receipt.get('synthesis_mode')}`",
            f"- **Sources Included:** `{receipt.get('tabs_succeeded')}` OK / `{receipt.get('tabs_requested')}` requested",
        ]
    )
    if box_a:
        lines.extend(
            [
                "```json",
                json.dumps(box_a, indent=2),
                "```",
            ]
        )

    lines.extend(
        [
            "",
            "## Box-Z Synthesis Card",
            f"- **Actionable Status:** `{receipt.get('tabs_succeeded')} succeeded, {receipt.get('tabs_handoff_required')} paused for human handoff, {receipt.get('tabs_failed')} failed`",
            f"- **Elapsed:** `{receipt.get('elapsed_s')}s`",
        ]
    )
    if box_z:
        lines.extend(
            [
                "```json",
                json.dumps(box_z, indent=2),
                "```",
            ]
        )

    lines.extend(
        [
            "",
            "## Honesty & Synthesis Metadata",
            f"- **Jev Model:** `{receipt.get('jev_model')}`",
            f"- **Pricing Basis:** `{receipt.get('jev_pricing_basis')}`",
            f"- **Synthesis Mode:** `{receipt.get('synthesis_mode')}`",
            f"- **Jev Calls:** `{receipt.get('jev_calls')}`",
            f"- **Jev Call ID:** `{receipt.get('jev_call_id')}`",
            f"- **Jev Call IDs:** `{json.dumps(jev_call_ids)}`",
            f"- **Fallback Reason:** `{receipt.get('jev_fallback_reason')}`",
            f"- **Estimated Cost (USD):** `{receipt.get('estimated_cost_usd')}`",
        ]
    )
    return "\n".join(lines) + "\n"


def _resolve_out_dir(out_arg: str | None, topic: str) -> Path:
    if not out_arg:
        return Path(".ops") / "research" / _slugify(topic)
    p = Path(out_arg)
    if p.suffix.lower() in (".md", ".json"):
        return p.parent
    return p


def run_research_swarm(
    *,
    topic: str,
    urls: Sequence[str] = (),
    out_dir: str | Path | None = None,
    mode: str = "auto",
    max_per_domain: int = DEFAULT_MAX_PER_DOMAIN,
    budget_usd: float = DEFAULT_BUDGET_USD,
    allow_loopback: bool = False,
    allow_public_https: bool = True,
    captures_dir: str | Path = DEFAULT_CAPTURES_DIR,
    no_jev: bool = False,
    domain_min_intervals_s: Mapping[str, float] | None = None,
    refresh_pyramid_enabled: bool = False,
    pyramid_path: str | Path = DEFAULT_PYRAMID_PATH,
) -> dict[str, Any]:
    """Execute the Ghost Hands Research Swarm and write pyramid + receipt artifacts."""
    t0 = time.monotonic()
    clean_urls = [u.strip() for u in urls if isinstance(u, str) and u.strip()]
    headroom = compute_dynamic_headroom()
    target_dir = _resolve_out_dir(str(out_dir) if out_dir is not None else None, topic)
    captures_path = Path(captures_dir)

    mode_norm = str(mode or "auto").strip().lower()
    if mode_norm not in ("auto", "browser", "http"):
        raise ValueError(f"Unsupported mode: {mode!r}; expected auto|browser|http")

    mode_used = mode_norm
    results: list[dict[str, Any]] = []
    retry_after_events: list[dict[str, Any]] = []

    if mode_norm == "browser":
        mode_used = "browser"
        results, retry_after_events = asyncio.run(
            _run_browser_swarm(
                clean_urls,
                topic=topic,
                max_per_domain=max_per_domain,
                allow_public_https=allow_public_https,
                allow_loopback=allow_loopback,
                captures_dir=captures_path,
            )
        )
    elif mode_norm == "auto":
        try:
            results, retry_after_events = asyncio.run(
                _run_browser_swarm(
                    clean_urls,
                    topic=topic,
                    max_per_domain=max_per_domain,
                    allow_public_https=allow_public_https,
                    allow_loopback=allow_loopback,
                    captures_dir=captures_path,
                )
            )
            mode_used = "browser"
            browser_ok = sum(1 for r in results if r.get("status") == STATUS_OK)
            if clean_urls and browser_ok == 0:
                results, retry_after_events = asyncio.run(
                    _run_http_swarm(
                        clean_urls,
                        max_per_domain=max_per_domain,
                        allow_public_https=allow_public_https,
                        allow_loopback=allow_loopback,
                        domain_min_intervals_s=domain_min_intervals_s,
                    )
                )
                mode_used = "http"
        except Exception:
            results, retry_after_events = asyncio.run(
                _run_http_swarm(
                    clean_urls,
                    max_per_domain=max_per_domain,
                    allow_public_https=allow_public_https,
                    allow_loopback=allow_loopback,
                    domain_min_intervals_s=domain_min_intervals_s,
                )
            )
            mode_used = "http"
    else:
        mode_used = "http"
        results, retry_after_events = asyncio.run(
            _run_http_swarm(
                clean_urls,
                max_per_domain=max_per_domain,
                allow_public_https=allow_public_https,
                allow_loopback=allow_loopback,
                domain_min_intervals_s=domain_min_intervals_s,
            )
        )

    ok_items = [r for r in results if r.get("status") == STATUS_OK]
    if ok_items:
        allocated = allocate_dynamic_excerpts(
            ok_items,
            batch_char_budget=DEFAULT_JEV_BATCH_CHAR_BUDGET,
        )
        for item, excerpt in zip(ok_items, allocated):
            item["excerpt"] = excerpt
            item["fenced_excerpt"] = fence_untrusted_web_content(
                excerpt,
                url=str(item.get("url") or ""),
                title=str(item.get("title") or ""),
            )

    by_extractor_kind: dict[str, int] = {}
    nav_ratios: list[float] = []
    total_raw_chars = 0
    total_extracted_chars = 0
    for r in results:
        kind = r.get("extractor_kind")
        if kind:
            by_extractor_kind[str(kind)] = by_extractor_kind.get(str(kind), 0) + 1
        ratio = r.get("nav_chrome_ratio")
        if isinstance(ratio, (int, float)):
            nav_ratios.append(float(ratio))
        total_raw_chars += int(r.get("raw_chars") or 0)
        total_extracted_chars += int(r.get("extracted_chars") or 0)
    extraction_stats = {
        "avg_nav_chrome_ratio": round(sum(nav_ratios) / len(nav_ratios), 4) if nav_ratios else 0.0,
        "by_extractor_kind": by_extractor_kind,
        "total_raw_chars": total_raw_chars,
        "total_extracted_chars": total_extracted_chars,
    }

    synth = _synthesize_with_jev(
        topic=topic,
        results=results,
        budget_usd=budget_usd,
        no_jev=no_jev,
        ledger_db_path=target_dir / "jev_budget.sqlite3",
    )

    tabs_succeeded = sum(1 for r in results if r.get("status") == STATUS_OK)
    tabs_handoff = sum(1 for r in results if r.get("status") == STATUS_HUMAN_HANDOFF_REQUIRED)
    tabs_failed = len(results) - tabs_succeeded - tabs_handoff

    target_dir.mkdir(parents=True, exist_ok=True)
    pyramid_md_path = target_dir / "PRIOR_ART_PYRAMID.md"
    receipt_path = target_dir / "research_receipt.json"

    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "topic": topic,
        "mode_used": mode_used,
        "browser_mode": "persistent_profile",
        "allow_live_browser_attach": False,
        "headroom": headroom,
        "max_per_domain": int(max_per_domain),
        "tabs_requested": len(clean_urls),
        "tabs_succeeded": tabs_succeeded,
        "tabs_handoff_required": tabs_handoff,
        "tabs_failed": tabs_failed,
        "retry_after_events": retry_after_events,
        "extraction_stats": extraction_stats,
        "synthesis_mode": synth["synthesis_mode"],
        "jev_model": HOSTED_JEV_MODEL_ID,
        "jev_pricing_basis": HOSTED_JEV_PRICING_BASIS,
        "jev_calls": synth["jev_calls"],
        "jev_call_id": synth.get("jev_call_id"),
        "jev_call_ids": list(synth.get("jev_call_ids") or []),
        "jev_fallback_reason": synth["jev_fallback_reason"],
        "estimated_cost_usd": synth["estimated_cost_usd"],
        "box_a": synth.get("box_a", {}),
        "box_z": synth.get("box_z", {}),
        "captures_dir": str(captures_path),
        "artifacts": {
            "prior_art_pyramid": str(pyramid_md_path),
            "research_receipt": str(receipt_path),
        },
        "elapsed_s": round(time.monotonic() - t0, 4),
        "results": results,
    }

    if refresh_pyramid_enabled:
        pyramid_sources = [
            {
                "url": r.get("url", ""),
                "title": r.get("title", ""),
                "text": r.get("full_text") or r.get("excerpt") or "",
                "status": r.get("status", ""),
                "extractor_kind": r.get("extractor_kind"),
                "nav_chrome_ratio": r.get("nav_chrome_ratio"),
            }
            for r in results
        ]
        receipt["pyramid_refresh"] = refresh_pyramid(
            pyramid_sources,
            pyramid_path=pyramid_path,
            topic=topic,
            no_jev=no_jev,
            budget_usd=budget_usd,
            ledger_db_path=target_dir / "jev_budget.sqlite3",
        )

    pyramid_md_path.write_text(_render_prior_art_markdown(receipt), encoding="utf-8")
    receipt_path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    return receipt


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.research_swarm",
        description="Run a parallel Ghost Hands SOTA Research Swarm.",
    )
    parser.add_argument("--topic", required=True, help="Research topic or query.")
    parser.add_argument(
        "--urls",
        nargs="*",
        action="append",
        default=[],
        help="Target URLs (supports both --urls u1 u2 and repeated --urls).",
    )
    parser.add_argument("--out", default=None, help="Output directory (default: .ops/research/<slug>).")
    parser.add_argument("--mode", choices=("auto", "browser", "http"), default="auto")
    parser.add_argument("--max-per-domain", type=int, default=DEFAULT_MAX_PER_DOMAIN)
    parser.add_argument("--budget-usd", type=float, default=DEFAULT_BUDGET_USD)
    parser.add_argument("--allow-loopback", action="store_true", default=False)
    parser.add_argument(
        "--allow-public-https",
        dest="allow_public_https",
        action="store_true",
        default=True,
    )
    parser.add_argument(
        "--no-public-https",
        dest="allow_public_https",
        action="store_false",
    )
    parser.add_argument("--captures-dir", default=DEFAULT_CAPTURES_DIR)
    parser.add_argument("--no-jev", action="store_true", default=False)
    parser.add_argument("--refresh-pyramid", action="store_true", default=False)
    parser.add_argument("--pyramid-path", default=DEFAULT_PYRAMID_PATH)
    parser.add_argument("--json", action="store_true", default=False)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    flat_urls = [url for group in (args.urls or []) for url in group]
    receipt = run_research_swarm(
        topic=args.topic,
        urls=flat_urls,
        out_dir=args.out,
        mode=args.mode,
        max_per_domain=args.max_per_domain,
        budget_usd=args.budget_usd,
        allow_loopback=args.allow_loopback,
        allow_public_https=args.allow_public_https,
        captures_dir=args.captures_dir,
        no_jev=args.no_jev,
        refresh_pyramid_enabled=args.refresh_pyramid,
        pyramid_path=args.pyramid_path,
    )
    if args.json:
        print(json.dumps(receipt, indent=2))
    else:
        print(
            f"Research Swarm complete: {receipt['tabs_succeeded']}/{receipt['tabs_requested']} OK, "
            f"{receipt['tabs_handoff_required']} handoff, {receipt['tabs_failed']} failed "
            f"({receipt['mode_used']}, synthesis={receipt['synthesis_mode']}) -> "
            f"{receipt['artifacts']['prior_art_pyramid']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
