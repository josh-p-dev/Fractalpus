"""Live Embedded S2 ``:floor`` Autonomous Router & Cost-Arbitrage Engine.

Routes lightweight System-2 text tasks (SmartScript escalations, tool-log
compression, and general S2 prompts) to the configured OpenRouter ``:floor``
endpoint with ``provider_sort = "price"``, deterministic SHA-256 disk caching,
and append-only JSONL receipts in ``.ops/routing_ledger.jsonl``.

No artificial caps (no token caps, worker caps, daily budget caps, or forced
reasoning effort overrides) are applied here.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    OPENROUTER_ENDPOINT,
    estimate_openrouter_cost_usd,
)

S2_FLOOR_SYSTEM_ID: str = "s2_deepseek_floor"
S2_FLOOR_CACHE_DIRNAME: str = "s2_floor_cache"
ROUTING_LEDGER_FILENAME: str = "routing_ledger.jsonl"
DEFAULT_FRONTIER_INPUT_USD_PER_1M: float = 2.50
DEFAULT_FRONTIER_OUTPUT_USD_PER_1M: float = 10.00


@dataclass(frozen=True)
class S2FloorRouteResult:
    """Structured result for a single S2 ``:floor`` routing request."""

    ok: bool
    text: str
    model: str
    provider_sort: str
    cache_hit: bool
    cache_key: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    frontier_baseline_usd: float
    arbitrage_saved_usd: float
    latency_ms: float
    provenance: str
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _resolve_repo_root(repo_root: Path | str | None) -> Path:
    if repo_root is None:
        return Path.cwd().resolve()
    return Path(repo_root).resolve()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _ensure_floor_suffix(model: str) -> str:
    cleaned = model.strip()
    if not cleaned:
        cleaned = OPENROUTER_DEEPSEEK_V41_1214_MODEL
    if cleaned.endswith(":floor"):
        return cleaned
    return f"{cleaned}:floor"


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _estimate_frontier_cost_usd(input_tokens: int, output_tokens: int) -> float:
    cost = (
        input_tokens * DEFAULT_FRONTIER_INPUT_USD_PER_1M / 1_000_000.0
        + output_tokens * DEFAULT_FRONTIER_OUTPUT_USD_PER_1M / 1_000_000.0
    )
    return round(cost, 10)


def _compute_cache_key(
    *,
    model: str,
    provider_sort: str,
    prompt: str,
    system: str | None,
    task_kind: str,
) -> str:
    payload = json.dumps(
        {
            "model": model,
            "provider_sort": provider_sort,
            "task_kind": task_kind,
            "system": system or "",
            "prompt": prompt,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_openrouter_key_configured() -> bool:
    if os.environ.get("OPENROUTER_API_KEY", "").strip():
        return True
    try:
        from fractalpus.intel.openrouter_client import resolve_openrouter_key

        key = resolve_openrouter_key()
        return bool(key and str(key).strip())
    except (ImportError, OSError, RuntimeError, ValueError):
        return False


def resolve_s2_floor_config(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Resolve active S2 ``:floor`` model, provider sort, endpoint, and readiness."""
    root = _resolve_repo_root(repo_root)
    raw_model: str = OPENROUTER_DEEPSEEK_V41_1214_MODEL
    provider_sort: str = "price"

    try:
        from scripts.config_loader import load_config

        cfg = load_config(repo_root=root)
        if isinstance(cfg, Mapping):
            embedded = cfg.get("embedded_llm")
            if isinstance(embedded, Mapping):
                candidate = (
                    embedded.get("fast_model")
                    or embedded.get("default_model")
                    or OPENROUTER_DEEPSEEK_V41_1214_MODEL
                )
                if isinstance(candidate, str) and candidate.strip():
                    raw_model = candidate.strip()
                sort_val = embedded.get("fast_provider_sort")
                if isinstance(sort_val, str) and sort_val.strip():
                    provider_sort = sort_val.strip()
    except (ImportError, OSError, RuntimeError, ValueError, KeyError, TypeError):
        raw_model = OPENROUTER_DEEPSEEK_V41_1214_MODEL

    model = _ensure_floor_suffix(raw_model)
    # Enforce lowest-price provider sorting for :floor arbitrage.
    provider_sort = "price"
    transport_ready = _is_openrouter_key_configured()

    return {
        "model": model,
        "provider_sort": provider_sort,
        "endpoint": OPENROUTER_ENDPOINT,
        "transport_ready": transport_ready,
        "mode": "configured" if transport_ready else "offline_cache_only",
    }


def _cache_dir(root: Path) -> Path:
    return root / ".ops" / S2_FLOOR_CACHE_DIRNAME


def _routing_ledger_path(root: Path) -> Path:
    return root / ".ops" / ROUTING_LEDGER_FILENAME


def _read_cache_entry(cache_path: Path) -> dict[str, Any] | None:
    if not cache_path.is_file():
        return None
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    return None


def _write_cache_entry(cache_path: Path, payload: Mapping[str, Any]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(dict(payload), sort_keys=True, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _append_routing_receipt(
    ledger_path: Path,
    *,
    result: S2FloorRouteResult,
    task_kind: str,
) -> None:
    ts_utc = _utc_now_iso()
    receipt = {
        "system": S2_FLOOR_SYSTEM_ID,
        "model": result.model,
        "provider_sort": result.provider_sort,
        "task_kind": task_kind,
        "cache_hit": result.cache_hit,
        "cache_key": result.cache_key,
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "cost_usd": result.cost_usd,
        "frontier_baseline_usd": result.frontier_baseline_usd,
        "arbitrage_saved_usd": result.arbitrage_saved_usd,
        "latency_ms": result.latency_ms,
        "provenance": result.provenance,
        "ts_utc": ts_utc,
        "utc": ts_utc,
        "ok": result.ok,
    }
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n")


def route_s2_floor(
    prompt: str,
    *,
    system: str | None = None,
    repo_root: Path | str | None = None,
    task_kind: str = "general",
    transport: Callable[..., Mapping[str, Any]] | None = None,
    dry_run: bool = False,
    provenance: str | None = None,
    use_cache: bool = True,
) -> S2FloorRouteResult:
    """Route a text prompt through the S2 ``:floor`` router with SHA-256 caching."""
    t0 = time.perf_counter()
    root = _resolve_repo_root(repo_root)
    cfg = resolve_s2_floor_config(root)
    model = str(cfg["model"])
    provider_sort = str(cfg["provider_sort"])
    cache_key = _compute_cache_key(
        model=model,
        provider_sort=provider_sort,
        prompt=prompt,
        system=system,
        task_kind=task_kind,
    )
    cache_path = _cache_dir(root) / f"{cache_key}.json"
    ledger_path = _routing_ledger_path(root)

    # 1. Deterministic SHA-256 disk cache lookup.
    if use_cache:
        cached = _read_cache_entry(cache_path)
        if cached is not None:
            in_tok = int(cached.get("input_tokens") or 0)
            out_tok = int(cached.get("output_tokens") or 0)
            frontier_usd = float(
                cached.get("frontier_baseline_usd")
                if cached.get("frontier_baseline_usd") is not None
                else _estimate_frontier_cost_usd(in_tok, out_tok)
            )
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            result = S2FloorRouteResult(
                ok=True,
                text=str(cached.get("text") or ""),
                model=str(cached.get("model") or model),
                provider_sort=str(cached.get("provider_sort") or provider_sort),
                cache_hit=True,
                cache_key=cache_key,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_usd=0.0,
                frontier_baseline_usd=frontier_usd,
                arbitrage_saved_usd=frontier_usd,
                latency_ms=latency_ms,
                provenance=provenance or str(cached.get("provenance") or "cache_hit"),
                error=None,
            )
            _append_routing_receipt(ledger_path, result=result, task_kind=task_kind)
            return result

    # 2. Deterministic dry-run path (no network call, not persisted to cache).
    if dry_run:
        in_tok = _estimate_tokens((system or "") + "\n" + prompt)
        out_tok = 0
        frontier_usd = _estimate_frontier_cost_usd(in_tok, out_tok)
        est_cost = float(
            estimate_openrouter_cost_usd(in_tok, out_tok, model=model, cache_hit=False) or 0.0
        )
        saved_usd = round(max(0.0, frontier_usd - est_cost), 10)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        result = S2FloorRouteResult(
            ok=True,
            text=f"[dry_run:{task_kind}] cache_key={cache_key[:12]}",
            model=model,
            provider_sort=provider_sort,
            cache_hit=False,
            cache_key=cache_key,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=est_cost,
            frontier_baseline_usd=frontier_usd,
            arbitrage_saved_usd=saved_usd,
            latency_ms=latency_ms,
            provenance=provenance or "dry_run",
            error=None,
        )
        _append_routing_receipt(ledger_path, result=result, task_kind=task_kind)
        return result

    # 3. Injected transport path (used in tests and custom adapters).
    if transport is not None:
        effective_provenance = provenance or "synthetic_test"
        try:
            raw = transport(
                model=model,
                prompt=prompt,
                system=system,
                provider={"sort": provider_sort},
            )
            ok = bool(raw.get("ok", True))
            text = str(raw.get("text") or "")
            in_tok = int(
                raw.get("input_tokens")
                if raw.get("input_tokens") is not None
                else _estimate_tokens((system or "") + "\n" + prompt)
            )
            out_tok = int(
                raw.get("output_tokens")
                if raw.get("output_tokens") is not None
                else _estimate_tokens(text)
            )
            res_model = str(raw.get("model") or model)
            if raw.get("cost_usd") is not None:
                cost_usd = float(raw["cost_usd"])
            else:
                cost_usd = float(
                    estimate_openrouter_cost_usd(
                        in_tok, out_tok, model=res_model, cache_hit=False
                    )
                    or 0.0
                )
            frontier_usd = _estimate_frontier_cost_usd(in_tok, out_tok)
            saved_usd = round(max(0.0, frontier_usd - cost_usd), 10)
            latency_ms = round(
                float(raw.get("latency_ms"))
                if raw.get("latency_ms") is not None
                else (time.perf_counter() - t0) * 1000.0,
                3,
            )
            error = str(raw["error"]) if raw.get("error") else None
            result = S2FloorRouteResult(
                ok=ok,
                text=text,
                model=res_model,
                provider_sort=provider_sort,
                cache_hit=False,
                cache_key=cache_key,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_usd=cost_usd,
                frontier_baseline_usd=frontier_usd,
                arbitrage_saved_usd=saved_usd,
                latency_ms=latency_ms,
                provenance=effective_provenance,
                error=error,
            )
            if ok and use_cache:
                _write_cache_entry(
                    cache_path,
                    {
                        "cache_key": cache_key,
                        "model": res_model,
                        "provider_sort": provider_sort,
                        "task_kind": task_kind,
                        "text": text,
                        "input_tokens": in_tok,
                        "output_tokens": out_tok,
                        "frontier_baseline_usd": frontier_usd,
                        "provenance": effective_provenance,
                        "ts_utc": _utc_now_iso(),
                    },
                )
            _append_routing_receipt(ledger_path, result=result, task_kind=task_kind)
            return result
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError) as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            result = S2FloorRouteResult(
                ok=False,
                text="",
                model=model,
                provider_sort=provider_sort,
                cache_hit=False,
                cache_key=cache_key,
                input_tokens=0,
                output_tokens=0,
                cost_usd=0.0,
                frontier_baseline_usd=0.0,
                arbitrage_saved_usd=0.0,
                latency_ms=latency_ms,
                provenance=effective_provenance,
                error=str(exc),
            )
            _append_routing_receipt(ledger_path, result=result, task_kind=task_kind)
            return result

    # 4. Real OpenRouterFloorProvider path when OPENROUTER_API_KEY is configured.
    if not bool(cfg["transport_ready"]):
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        result = S2FloorRouteResult(
            ok=False,
            text="",
            model=model,
            provider_sort=provider_sort,
            cache_hit=False,
            cache_key=cache_key,
            input_tokens=0,
            output_tokens=0,
            cost_usd=0.0,
            frontier_baseline_usd=0.0,
            arbitrage_saved_usd=0.0,
            latency_ms=latency_ms,
            provenance=provenance or "offline_cache_only",
            error="offline_cache_only: OPENROUTER_API_KEY not configured",
        )
        _append_routing_receipt(ledger_path, result=result, task_kind=task_kind)
        return result

    effective_provenance = provenance or "live_execution"
    try:
        from fractalpus.smartscripts.s2_providers.base import MultimodalS2Request
        from fractalpus.smartscripts.s2_providers.openrouter_floor import (
            OpenRouterFloorProvider,
        )

        provider = OpenRouterFloorProvider(model=model)
        req = MultimodalS2Request(
            prompt=prompt,
            system=system,
            model=model,
            cwd=root,
        )
        resp = provider.invoke(req)
        ok = resp.status == "ok"
        text = str(resp.raw_text or "")
        in_tok = _estimate_tokens((system or "") + "\n" + prompt)
        out_tok = _estimate_tokens(text)
        res_model = str(resp.model or model)
        cost_usd = float(resp.cost_usd or 0.0)
        if cost_usd == 0.0 and ok:
            cost_usd = float(
                estimate_openrouter_cost_usd(
                    in_tok, out_tok, model=res_model, cache_hit=False
                )
                or 0.0
            )
        frontier_usd = _estimate_frontier_cost_usd(in_tok, out_tok)
        saved_usd = round(max(0.0, frontier_usd - cost_usd), 10)
        latency_ms = round(float(resp.latency_ms or (time.perf_counter() - t0) * 1000.0), 3)
        result = S2FloorRouteResult(
            ok=ok,
            text=text,
            model=res_model,
            provider_sort=provider_sort,
            cache_hit=False,
            cache_key=cache_key,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=cost_usd,
            frontier_baseline_usd=frontier_usd,
            arbitrage_saved_usd=saved_usd,
            latency_ms=latency_ms,
            provenance=effective_provenance,
            error=resp.error,
        )
        if ok and use_cache:
            _write_cache_entry(
                cache_path,
                {
                    "cache_key": cache_key,
                    "model": res_model,
                    "provider_sort": provider_sort,
                    "task_kind": task_kind,
                    "text": text,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "frontier_baseline_usd": frontier_usd,
                    "provenance": effective_provenance,
                    "ts_utc": _utc_now_iso(),
                },
            )
        _append_routing_receipt(ledger_path, result=result, task_kind=task_kind)
        return result
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError) as exc:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        result = S2FloorRouteResult(
            ok=False,
            text="",
            model=model,
            provider_sort=provider_sort,
            cache_hit=False,
            cache_key=cache_key,
            input_tokens=0,
            output_tokens=0,
            cost_usd=0.0,
            frontier_baseline_usd=0.0,
            arbitrage_saved_usd=0.0,
            latency_ms=latency_ms,
            provenance=effective_provenance,
            error=str(exc),
        )
        _append_routing_receipt(ledger_path, result=result, task_kind=task_kind)
        return result


def route_smartscript_escalation(
    script_name: str,
    failure_context: str,
    *,
    step_name: str = "",
    repo_root: Path | str | None = None,
    transport: Callable[..., Mapping[str, Any]] | None = None,
    dry_run: bool = False,
    provenance: str | None = None,
) -> S2FloorRouteResult:
    """Route a SmartScript failure escalation through the S2 ``:floor`` router."""
    step_part = f" (step: {step_name})" if step_name else ""
    system = (
        "You are an autonomous SmartScript escalation assistant. "
        "Diagnose the failure concisely and propose the minimal safe recovery action."
    )
    prompt = (
        f"SmartScript: {script_name}{step_part}\n"
        f"Failure context:\n{failure_context}"
    )
    return route_s2_floor(
        prompt,
        system=system,
        repo_root=repo_root,
        task_kind="smartscript_escalation",
        transport=transport,
        dry_run=dry_run,
        provenance=provenance,
    )


def compress_tool_log(
    log_text: str,
    *,
    source: str = "tool_log",
    repo_root: Path | str | None = None,
    transport: Callable[..., Mapping[str, Any]] | None = None,
    dry_run: bool = False,
    provenance: str | None = None,
) -> S2FloorRouteResult:
    """Compress verbose tool output into a concise summary via S2 ``:floor``."""
    system = (
        "Compress the tool log into key facts, errors, counts, and exit status. "
        "Preserve exact error lines and omit repetitive boilerplate."
    )
    prompt = f"Source: {source}\n\n{log_text}"
    return route_s2_floor(
        prompt,
        system=system,
        repo_root=repo_root,
        task_kind="tool_log_compression",
        transport=transport,
        dry_run=dry_run,
        provenance=provenance,
    )


def get_s2_floor_status(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Summarize S2 ``:floor`` configuration, cache stats, and ledger receipts."""
    root = _resolve_repo_root(repo_root)
    cfg = resolve_s2_floor_config(root)
    cache_dir = _cache_dir(root)
    ledger_path = _routing_ledger_path(root)

    cache_entries = 0
    if cache_dir.is_dir():
        cache_entries = sum(1 for p in cache_dir.glob("*.json") if p.is_file())

    total_requests = 0
    cache_hits = 0
    cumulative_cost_usd = 0.0
    cumulative_arbitrage_saved_usd = 0.0
    s2_floor_requests = 0

    if ledger_path.is_file():
        try:
            with ledger_path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    raw = line.strip()
                    if not raw:
                        continue
                    try:
                        rec = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, Mapping):
                        continue
                    total_requests += 1
                    if rec.get("system") == S2_FLOOR_SYSTEM_ID:
                        s2_floor_requests += 1
                        if rec.get("cache_hit"):
                            cache_hits += 1
                        cumulative_cost_usd += float(rec.get("cost_usd") or 0.0)
                        cumulative_arbitrage_saved_usd += float(
                            rec.get("arbitrage_saved_usd") or 0.0
                        )
        except OSError:
            pass

    cache_hit_rate = (
        round(cache_hits / s2_floor_requests, 4) if s2_floor_requests > 0 else 0.0
    )

    s2_deepseek_floor_share_pct = 0.0
    try:
        from fractalpus.rsi.compounding_scorecard import compute_compounding_scorecard

        scorecard = compute_compounding_scorecard(root)
        if isinstance(scorecard, Mapping):
            share = scorecard.get("s2_deepseek_floor_share_pct")
            if share is not None:
                s2_deepseek_floor_share_pct = float(share)
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, KeyError):
        if total_requests > 0:
            s2_deepseek_floor_share_pct = round(
                (s2_floor_requests / total_requests) * 100.0, 2
            )

    return {
        "model": cfg["model"],
        "provider_sort": cfg["provider_sort"],
        "endpoint": cfg["endpoint"],
        "transport_ready": cfg["transport_ready"],
        "mode": cfg["mode"],
        "cache_dir": str(cache_dir),
        "cache_entries": cache_entries,
        "total_requests": s2_floor_requests,
        "cache_hits": cache_hits,
        "cache_hit_rate": cache_hit_rate,
        "cumulative_cost_usd": round(cumulative_cost_usd, 10),
        "cumulative_arbitrage_saved_usd": round(cumulative_arbitrage_saved_usd, 10),
        "s2_deepseek_floor_share_pct": s2_deepseek_floor_share_pct,
        "routing_ledger_path": str(ledger_path),
    }


__all__ = [
    "DEFAULT_FRONTIER_INPUT_USD_PER_1M",
    "DEFAULT_FRONTIER_OUTPUT_USD_PER_1M",
    "ROUTING_LEDGER_FILENAME",
    "S2_FLOOR_CACHE_DIRNAME",
    "S2_FLOOR_SYSTEM_ID",
    "S2FloorRouteResult",
    "compress_tool_log",
    "get_s2_floor_status",
    "resolve_s2_floor_config",
    "route_s2_floor",
    "route_smartscript_escalation",
]
