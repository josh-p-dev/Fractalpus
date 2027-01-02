"""HTTP fetcher and Ghost Hands web_swarm bridge adapters."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import time
from collections.abc import Callable, Mapping
from typing import Any

from .capsule import (
    _empty_capsule,
    _enrich_hyper_capsule,
    _extract_host,
    _extract_origin,
    _normalize_capsule,
    classify_source_kind,
)
from .constants import STATUS_BLOCKED, STATUS_HUMAN_HANDOFF_REQUIRED
from .guards import _apply_access_block_check, _load_http_fetcher


def try_load_web_swarm_orchestrator() -> tuple[Any | None, str | None]:
    """Dynamically import ``fractalpus.ghost_hands.web_swarm`` if available.

    Returns ``(module, None)`` when ``WebSwarmOrchestrator``, ``TabTaskSpec``,
    and ``TabActionStep`` are all exposed, else ``(None, reason_str)``.
    """
    try:
        mod = importlib.import_module("fractalpus.ghost_hands.web_swarm")
    except Exception as exc:  # noqa: BLE001
        return None, f"web_swarm_import_unavailable: {type(exc).__name__}: {exc}"
    required = ("WebSwarmOrchestrator", "TabTaskSpec", "TabActionStep")
    missing = [name for name in required if not hasattr(mod, name)]
    if missing:
        return None, f"web_swarm_missing_symbols: {', '.join(missing)}"
    return mod, None


def _build_callable_kwargs(fn: Callable[..., Any], candidates: Mapping[str, Any]) -> dict[str, Any]:
    """Filter keyword arguments to those accepted by *fn*."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    params = sig.parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(candidates)
    return {
        name: value
        for name, value in candidates.items()
        if name in params
        and params[name].kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }


async def _invoke_http_fetcher(
    fetcher: Callable[..., Any] | None,
    url: str,
    *,
    timeout_s: float,
    strict_robots: bool,
    allow_private: bool,
    resolver: Callable[[str], Any] | None,
    robots_fetcher: Callable[[str], tuple[int, str]] | None,
) -> Mapping[str, Any]:
    if fetcher is None:
        http_mod = _load_http_fetcher()
        return await asyncio.to_thread(
            http_mod.fetch_static_url,
            url,
            timeout_s=timeout_s,
            strict_robots=strict_robots,
            allow_private=allow_private,
            resolver=resolver,
            robots_fetcher=robots_fetcher,
        )
    candidates = {
        "timeout_s": timeout_s,
        "strict_robots": strict_robots,
        "allow_private": allow_private,
        "resolver": resolver,
        "robots_fetcher": robots_fetcher,
    }
    kwargs = _build_callable_kwargs(fetcher, candidates)
    if inspect.iscoroutinefunction(fetcher):
        return await fetcher(url, **kwargs)
    res = await asyncio.to_thread(fetcher, url, **kwargs)
    if inspect.isawaitable(res):
        return await res
    return res


def _normalize_http_result_to_capsule(
    url: str, raw: Mapping[str, Any] | Any, *, elapsed_ms: float
) -> tuple[dict[str, Any], str]:
    if not isinstance(raw, Mapping):
        return (
            _empty_capsule(
                url,
                error=f"invalid_http_fetcher_result: {type(raw).__name__}",
                elapsed_ms=elapsed_ms,
            ),
            "",
        )
    raw_sha = str(raw.get("content_sha256") or "")
    error_val = raw.get("error")
    block_reason_val = raw.get("block_reason")
    error = str(error_val) if error_val else None
    block_reason = str(block_reason_val) if block_reason_val else None
    final_url = str(raw.get("final_url") or url)
    http_status = raw.get("http_status")
    status_int = (
        http_status if isinstance(http_status, int) and not isinstance(http_status, bool) else None
    )

    capsule_in: dict[str, Any] = {
        "title": raw.get("title", ""),
        "final_url": final_url,
        "headings": raw.get("headings") or [],
        "text_blocks": raw.get("text_blocks")
        or ([str(raw.get("text"))] if raw.get("text") else []),
        "code_blocks": raw.get("code_blocks") or [],
        "links": raw.get("links") or [],
        "console_errors": raw.get("console_errors") or [],
    }
    capsule = _normalize_capsule(
        url,
        capsule_in,
        elapsed_ms=elapsed_ms,
        error=error,
        block_reason=block_reason,
    )
    if block_reason is None and error is None:
        capsule = _apply_access_block_check(capsule, http_status=status_int)
    elif block_reason in ("BLOCKED_BY_CAPTCHA", "AUTH_REQUIRED"):
        capsule = _empty_capsule(
            url,
            error=error or block_reason,
            elapsed_ms=elapsed_ms,
            block_reason=block_reason,
            final_url=final_url,
        )
    return capsule, raw_sha


def _build_web_swarm_tasks(
    allowed_entries: list[tuple[int, str]],
    *,
    web_swarm_mod: Any | None,
    timeout_s: float,
) -> list[Any]:
    tasks: list[Any] = []
    spec_cls = getattr(web_swarm_mod, "TabTaskSpec", None) if web_swarm_mod is not None else None
    step_cls = getattr(web_swarm_mod, "TabActionStep", None) if web_swarm_mod is not None else None

    for idx, url in allowed_entries:
        task_id = f"scout-{idx}"
        origin = _extract_origin(url)
        source_kind = classify_source_kind(url)
        steps: list[Any]
        if step_cls is not None:
            try:
                step_kwargs = _build_callable_kwargs(
                    step_cls,
                    {"action": "extract", "params": {"format": "markdown"}},
                )
                steps = (
                    [step_cls(**step_kwargs)]
                    if step_kwargs
                    else [{"action": "extract", "params": {"format": "markdown"}}]
                )
            except Exception:  # noqa: BLE001
                steps = [{"action": "extract", "params": {"format": "markdown"}}]
        else:
            steps = [{"action": "extract", "params": {"format": "markdown"}}]

        if spec_cls is not None:
            spec_candidates = {
                "tab_id": task_id,
                "task_id": task_id,
                "url": url,
                "origin": origin,
                "source_kind": source_kind,
                "steps": tuple(steps),
                "deadline_s": timeout_s,
                "timeout_s": timeout_s,
                "timeout": timeout_s,
                "extract_format": "markdown",
            }
            spec_kwargs = _build_callable_kwargs(spec_cls, spec_candidates)
            try:
                tasks.append(spec_cls(**spec_kwargs))
                continue
            except Exception:  # noqa: BLE001, S110
                pass
        tasks.append(
            {
                "tab_id": task_id,
                "task_id": task_id,
                "url": url,
                "origin": origin,
                "source_kind": source_kind,
                "steps": steps,
                "deadline_s": timeout_s,
                "timeout_s": timeout_s,
            }
        )
    return tasks


def _map_swarm_handoff_reason(handoff: Mapping[str, Any] | None, error: str | None) -> str:
    tokens: list[str] = []
    if isinstance(handoff, Mapping):
        tokens.append(str(handoff.get("category") or ""))
        tokens.append(str(handoff.get("reason") or ""))
    if error:
        tokens.append(str(error))
    haystack = " ".join(tokens).lower()
    if any(
        k in haystack
        for k in ("login", "signin", "sign-in", "auth", "mfa", "2fa", "otp", "payment", "password")
    ):
        return "AUTH_REQUIRED"
    return "BLOCKED_BY_CAPTCHA"


def _extract_swarm_item_capsule(url: str, item: Any) -> tuple[dict[str, Any], str]:
    if isinstance(item, Mapping):
        raw = item
    elif hasattr(item, "__dict__"):
        raw = dict(vars(item))
    else:
        return _empty_capsule(url, error=f"invalid_web_swarm_result: {type(item).__name__}"), ""

    # Unwrap nested capsule / result dicts if present
    nested = raw.get("capsule") or raw.get("result") or raw.get("data")
    merged: dict[str, Any] = dict(nested) if isinstance(nested, Mapping) else dict(raw)
    for k in (
        "url",
        "final_url",
        "error",
        "block_reason",
        "elapsed_ms",
        "elapsed_s",
        "http_status",
        "content_sha256",
        "status",
        "handoff",
        "extracted_text",
    ):
        if k not in merged and k in raw and raw[k] is not None:
            merged[k] = raw[k]
    merged.setdefault("url", url)

    if not merged.get("text_blocks") and not merged.get("text") and merged.get("extracted_text"):
        merged["text"] = str(merged["extracted_text"])

    elapsed_ms_val = merged.get("elapsed_ms")
    if elapsed_ms_val is not None:
        try:
            elapsed_ms = max(0.0, float(elapsed_ms_val))
        except (TypeError, ValueError):
            elapsed_ms = 0.0
    elif merged.get("elapsed_s") is not None:
        try:
            elapsed_ms = max(0.0, float(merged["elapsed_s"]) * 1000.0)
        except (TypeError, ValueError):
            elapsed_ms = 0.0
    else:
        elapsed_ms = 0.0

    item_status = str(merged.get("status") or "").strip().upper()
    raw_handoff = merged.get("handoff") if isinstance(merged.get("handoff"), Mapping) else None
    if item_status == STATUS_HUMAN_HANDOFF_REQUIRED or (
        raw_handoff is not None and bool(raw_handoff.get("required"))
    ):
        reason = merged.get("block_reason") or _map_swarm_handoff_reason(
            raw_handoff,
            str(merged["error"]) if merged.get("error") else None,
        )
        cap = _empty_capsule(
            url,
            error=str(merged.get("error") or reason),
            elapsed_ms=elapsed_ms,
            block_reason=str(reason),
            final_url=str(merged.get("final_url") or url),
        )
        cap["handoff"] = (
            dict(raw_handoff)
            if raw_handoff is not None
            else {
                "required": True,
                "status": STATUS_HUMAN_HANDOFF_REQUIRED,
                "reason": str(reason),
            }
        )
        return cap, str(merged.get("content_sha256") or "")

    if item_status == STATUS_BLOCKED and not merged.get("block_reason"):
        err_text = str(merged.get("error") or "").lower()
        if any(
            k in err_text
            for k in (
                "ssrf",
                "private",
                "loopback",
                "metadata",
                "169.254",
                "127.0.0.1",
                "localhost",
                "scheme",
            )
        ):
            merged["block_reason"] = "BLOCKED_SSRF"
        elif "robot" in err_text:
            merged["block_reason"] = "BLOCKED_ROBOTS"
        else:
            merged["block_reason"] = "BLOCKED"

    return _normalize_http_result_to_capsule(url, merged, elapsed_ms=elapsed_ms)


async def _run_web_swarm_bridge(
    allowed_entries: list[tuple[int, str]],
    *,
    orchestrator: Any | None,
    web_swarm_mod: Any | None,
    max_concurrency: int,
    max_per_domain: int | None,
    timeout_s: float,
    farm_wall_clock_s: float,
) -> tuple[dict[int, dict[str, Any]], dict[int, float], int, dict[str, int]]:
    active_orch = orchestrator
    if active_orch is None:
        if web_swarm_mod is None:
            raise RuntimeError("web_swarm module unavailable")
        orch_cls = web_swarm_mod.WebSwarmOrchestrator
        init_kwargs = _build_callable_kwargs(
            orch_cls.__init__,
            {
                "max_concurrency": max_concurrency,
                "max_tabs": max_concurrency,
                "max_per_domain": max_per_domain,
                "max_per_host": max_per_domain,
                "timeout_s": timeout_s,
                "per_tab_timeout_s": timeout_s,
            },
        )
        active_orch = orch_cls(**init_kwargs)

    tasks = _build_web_swarm_tasks(
        allowed_entries,
        web_swarm_mod=web_swarm_mod,
        timeout_s=timeout_s,
    )

    method = None
    if callable(active_orch) and not hasattr(active_orch, "run_batch"):
        method = active_orch
    else:
        for name in (
            "run_batch",
            "execute_batch",
            "run_tasks_async",
            "run_tasks",
            "execute_tasks",
            "run_swarm",
            "scout_urls",
            "run",
            "execute",
        ):
            cand = getattr(active_orch, name, None)
            if callable(cand):
                method = cand
                break
    if method is None:
        raise RuntimeError("web_swarm orchestrator exposes no supported batch execution method")

    call_kwargs = _build_callable_kwargs(
        method,
        {
            "max_concurrency": max_concurrency,
            "max_per_domain": max_per_domain,
            "timeout_s": timeout_s,
            "farm_wall_clock_s": farm_wall_clock_s,
        },
    )
    t0 = time.perf_counter()
    if inspect.iscoroutinefunction(method):
        raw_results = await asyncio.wait_for(
            method(tasks, **call_kwargs),
            timeout=farm_wall_clock_s,
        )
    else:
        raw_res = await asyncio.wait_for(
            asyncio.to_thread(method, tasks, **call_kwargs),
            timeout=farm_wall_clock_s,
        )
        if inspect.isawaitable(raw_res):
            raw_results = await asyncio.wait_for(raw_res, timeout=farm_wall_clock_s)
        else:
            raw_results = raw_res
    batch_elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    by_url_or_id: dict[str, Any] = {}
    ordered_items: list[Any] = []
    if isinstance(raw_results, Mapping):
        if isinstance(raw_results.get("results"), (list, tuple)):
            ordered_items = list(raw_results["results"])
        elif isinstance(raw_results.get("capsules"), (list, tuple)):
            ordered_items = list(raw_results["capsules"])
        else:
            by_url_or_id = {str(k): v for k, v in raw_results.items()}
    elif isinstance(raw_results, (list, tuple)):
        ordered_items = list(raw_results)
    elif isinstance(getattr(raw_results, "results", None), (list, tuple)):
        ordered_items = list(raw_results.results)
    elif isinstance(getattr(raw_results, "capsules", None), (list, tuple)):
        ordered_items = list(raw_results.capsules)
    else:
        raise TypeError(f"Unsupported web_swarm result type: {type(raw_results).__name__}")

    for item in ordered_items:
        if isinstance(item, Mapping):
            key_url = item.get("url")
            key_id = item.get("task_id") or item.get("tab_id")
            if key_url:
                by_url_or_id[str(key_url)] = item
            if key_id:
                by_url_or_id[str(key_id)] = item
        else:
            item_url = getattr(item, "url", None)
            item_id = getattr(item, "task_id", None) or getattr(item, "tab_id", None)
            if item_url:
                by_url_or_id[str(item_url)] = item
            if item_id:
                by_url_or_id[str(item_id)] = item

    out_capsules: dict[int, dict[str, Any]] = {}
    out_elapsed: dict[int, float] = {}
    domain_counts: dict[str, int] = {}
    per_item_fallback_ms = (
        round(batch_elapsed_ms / len(allowed_entries), 2) if allowed_entries else 0.0
    )
    for pos, (idx, url) in enumerate(allowed_entries):
        host = _extract_host(url)
        if host:
            domain_counts[host] = domain_counts.get(host, 0) + 1
        item = by_url_or_id.get(url)
        if item is None:
            item = by_url_or_id.get(f"scout-{idx}")
        if item is None and pos < len(ordered_items):
            item = ordered_items[pos]
        if item is None:
            cap = _empty_capsule(
                url, error="web_swarm_missing_result", elapsed_ms=per_item_fallback_ms
            )
            raw_sha = ""
        else:
            cap, raw_sha = _extract_swarm_item_capsule(url, item)
            if not cap.get("elapsed_ms"):
                cap["elapsed_ms"] = per_item_fallback_ms
        enriched = _enrich_hyper_capsule(cap, raw_content_sha256=raw_sha)
        out_capsules[idx] = enriched
        out_elapsed[idx] = float(enriched.get("elapsed_ms") or 0.0)

    orch_max = getattr(active_orch, "max_in_flight", None)
    if isinstance(orch_max, int) and orch_max >= 0:
        max_in_flight = orch_max
    else:
        max_in_flight = min(len(allowed_entries), max_concurrency)
    per_domain_peak = {
        host: (min(count, max_per_domain) if max_per_domain is not None else count)
        for host, count in domain_counts.items()
    }
    return out_capsules, out_elapsed, max_in_flight, per_domain_peak
