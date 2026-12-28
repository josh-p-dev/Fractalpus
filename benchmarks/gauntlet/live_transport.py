"""Pure HTTP transport helpers for live External Gauntlet arenas.

Kept free of environment-variable reads so credential lookup stays isolated in
the caller while this module performs only explicit-key ``urllib.request`` I/O.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any
import urllib.request

from .contracts import (
    resolve_jev_endpoint,
    resolve_jev_model,
    resolve_openrouter_endpoint,
    resolve_openrouter_s2_model,
)


def _call_openrouter_live(
    messages: list[dict[str, Any]],
    *,
    api_key: str = "",
    model: str | None = None,
    endpoint: str | None = None,
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    """Execute a live OpenRouter chat completion call via stdlib urllib (zero max_tokens/USD caps)."""
    from fractalpus.budget.ledger import (
        OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M,
        OPENROUTER_DEEPSEEK_V41_1214_OUTPUT_USD_PER_1M,
    )

    key = api_key.strip()
    if not key:
        raise RuntimeError("OPENROUTER_API_KEY unset; refusing to fake live LLM pass")

    target_url = endpoint or resolve_openrouter_endpoint()
    target_model = model or resolve_openrouter_s2_model()
    payload = {
        "model": target_model,
        "messages": messages,
        "provider": {"sort": "price"},
    }
    body_bytes = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        target_url,
        data=body_bytes,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw_bytes = resp.read()
    latency_s = time.perf_counter() - t0
    response_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    raw = json.loads(raw_bytes.decode("utf-8"))

    usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
    raw_cost = usage.get("cost_usd", usage.get("cost"))
    if isinstance(raw_cost, (int, float)):
        cost_usd = float(raw_cost)
    else:
        prompt_tokens = float(usage.get("prompt_tokens") or 0.0)
        completion_tokens = float(usage.get("completion_tokens") or 0.0)
        cost_usd = (
            (prompt_tokens / 1_000_000.0) * float(OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M)
            + (completion_tokens / 1_000_000.0) * float(OPENROUTER_DEEPSEEK_V41_1214_OUTPUT_USD_PER_1M)
        )

    choices = raw.get("choices") or []
    content = ""
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message")
        if isinstance(msg, dict):
            content = str(msg.get("content") or "")

    return {
        "request_id": str(raw.get("id") or ""),
        "content": content,
        "response_sha256": response_sha256,
        "latency_s": latency_s,
        "cost_usd": cost_usd,
        "usage": usage,
        "model": str(raw.get("model") or target_model),
        "raw": raw,
    }


def _call_jev_live(
    payload_body: dict[str, Any],
    *,
    api_key: str = "",
    model: str | None = None,
    endpoint: str | None = None,
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    """Execute a live Hosted Jev HTTP call via stdlib urllib."""
    key = api_key.strip()
    if not key:
        raise RuntimeError("JEV_API_KEY unset; refusing to fake live CUL pass")

    target_url = endpoint or resolve_jev_endpoint()
    target_model = model or resolve_jev_model()
    payload = dict(payload_body)
    payload["model"] = target_model

    body_bytes = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        target_url,
        data=body_bytes,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw_bytes = resp.read()
    latency_s = time.perf_counter() - t0
    response_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    raw = json.loads(raw_bytes.decode("utf-8"))

    raw_cost = raw.get("cost_usd", raw.get("cost"))
    if not isinstance(raw_cost, (int, float)) and isinstance(raw.get("usage"), dict):
        raw_cost = raw["usage"].get("cost_usd", raw["usage"].get("cost"))
    cost_usd = float(raw_cost) if isinstance(raw_cost, (int, float)) else 0.0

    return {
        "call_id": str(raw.get("call_id") or raw.get("id") or ""),
        "response_sha256": response_sha256,
        "latency_s": latency_s,
        "cost_usd": cost_usd,
        "pred_point": raw.get("pred_point"),
        "pred_bbox": raw.get("pred_bbox"),
        "region_index": raw.get("region_index"),
        "model": str(raw.get("model") or target_model),
        "raw": raw,
    }
