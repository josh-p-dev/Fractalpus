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
    if not isinstance(raw, dict):
        raise ValueError("OpenRouter response must be a JSON object")
    if raw.get("error"):
        raise RuntimeError(f"OpenRouter provider error: {raw.get('error')}")
    request_id = str(raw.get("id") or "").strip()
    if not request_id:
        raise ValueError("OpenRouter response missing non-empty 'id'")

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
        "request_id": request_id,
        "content": content,
        "response_sha256": response_sha256,
        "latency_s": latency_s,
        "cost_usd": cost_usd,
        "usage": usage,
        "model": str(raw.get("model") or target_model),
        "raw": raw,
    }


def _extract_systemone_box_prediction(
    answers: dict[str, Any],
    *,
    physical_size: tuple[int, int] | None = None,
) -> tuple[tuple[int, int] | None, tuple[int, int, int, int] | None, int | None]:
    """Parse canonical SystemOne `answers` (box / choice / point) into pixel predictions."""
    locate = answers.get("locate")
    if locate is None and answers:
        locate = next(iter(answers.values()))
    if not isinstance(locate, dict):
        return None, None, None

    pred_point: tuple[int, int] | None = None
    pred_bbox: tuple[int, int, int, int] | None = None
    region_index: int | None = None

    box = locate.get("box") or locate.get("bbox")
    if isinstance(box, (list, tuple)) and len(box) == 4:
        vals = [float(v) for v in box]
        if physical_size and all(0.0 <= v <= 1.0 for v in vals):
            pw, ph = int(physical_size[0]), int(physical_size[1])
            x1, y1, x2, y2 = vals
            if x2 >= x1 and y2 >= y1:
                px = int(round(x1 * pw))
                py = int(round(y1 * ph))
                bw = max(1, int(round((x2 - x1) * pw)))
                bh = max(1, int(round((y2 - y1) * ph)))
                pred_bbox = (px, py, bw, bh)
                pred_point = (px + bw // 2, py + bh // 2)
        else:
            px, py, bw, bh = (int(round(v)) for v in vals)
            pred_bbox = (px, py, max(1, bw), max(1, bh))
            pred_point = (px + max(1, bw) // 2, py + max(1, bh) // 2)

    raw_pt = locate.get("point") or locate.get("pred_point")
    if pred_point is None and isinstance(raw_pt, (list, tuple)) and len(raw_pt) == 2:
        p0, p1 = float(raw_pt[0]), float(raw_pt[1])
        if physical_size and 0.0 <= p0 <= 1.0 and 0.0 <= p1 <= 1.0:
            pred_point = (int(round(p0 * physical_size[0])), int(round(p1 * physical_size[1])))
        else:
            pred_point = (int(round(p0)), int(round(p1)))

    raw_idx = locate.get("region_index")
    if isinstance(raw_idx, int) and not isinstance(raw_idx, bool):
        region_index = raw_idx
    else:
        choice = locate.get("choice") or locate.get("answer")
        if isinstance(choice, str) and choice.startswith("region_"):
            suffix = choice.split("region_", 1)[1]
            if suffix.isdigit():
                region_index = int(suffix)

    return pred_point, pred_bbox, region_index


def _call_jev_live(
    payload_body: dict[str, Any],
    *,
    api_key: str = "",
    model: str | None = None,
    endpoint: str | None = None,
    timeout_s: float = 60.0,
    physical_size: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Execute a live Hosted Jev SystemOne HTTP call via stdlib urllib."""
    key = api_key.strip()
    if not key:
        raise RuntimeError("JEV_API_KEY unset; refusing to fake live CUL pass")

    target_url = endpoint or resolve_jev_endpoint()
    target_model = model or resolve_jev_model()
    payload = dict(payload_body)
    payload["model"] = target_model
    if "state" not in payload or "questions" not in payload:
        raise ValueError("SystemOne Jev payload requires canonical 'state' and 'questions' keys")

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
    if not isinstance(raw, dict):
        raise ValueError("Hosted Jev response must be a JSON object")
    if raw.get("error"):
        raise RuntimeError(f"Hosted Jev provider error: {raw.get('error')}")

    resp_model = raw.get("model")
    answers = raw.get("answers")
    if not isinstance(resp_model, str) or not resp_model.strip():
        raise ValueError("Hosted Jev response missing non-empty 'model'")
    if not isinstance(answers, dict) or not answers:
        raise ValueError("Hosted Jev response missing non-empty 'answers' object")

    pred_point, pred_bbox, region_index = _extract_systemone_box_prediction(
        answers, physical_size=physical_size
    )

    raw_cost = raw.get("cost_usd", raw.get("cost"))
    if not isinstance(raw_cost, (int, float)) and isinstance(raw.get("usage"), dict):
        raw_cost = raw["usage"].get("cost_usd", raw["usage"].get("cost"))
    cost_usd = float(raw_cost) if isinstance(raw_cost, (int, float)) else 0.0

    call_id = str(raw.get("call_id") or raw.get("id") or f"jev-{response_sha256[:16]}").strip()

    return {
        "call_id": call_id,
        "response_sha256": response_sha256,
        "latency_s": latency_s,
        "cost_usd": cost_usd,
        "pred_point": pred_point,
        "pred_bbox": pred_bbox,
        "region_index": region_index,
        "answers": answers,
        "model": resp_model.strip(),
        "raw": raw,
    }
