"""Element indexing, benchmark, vision audit, and assertion builders."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.element_store import ElementStore
from fractalpus.ghost_hands.errors import KillSwitchError
from fractalpus.ghost_hands.jev_vision_pyramid import (
    JevVisualPyramid,
    VisionSearchBudget,
)
from fractalpus.ghost_hands.visual_cells.capture_constants import (
    _BLOCKING_SEVERITIES,
    _MAX_LOOKUP_PROBES,
    _VIEWPORT_HASH,
)


def _index_and_benchmark_elements(
    elements: list[dict[str, Any]],
    *,
    db_path: str | Path | None,
    app_origin: str,
    route_pattern: str,
) -> tuple[int, float, float]:
    """Index extracted elements into ElementStore and measure Tier-0/BM25F lookup latency."""
    store_target: str | Path = db_path if db_path is not None else ":memory:"
    with ElementStore(store_target) as store:
        for elem in elements:
            store.upsert(
                app_origin,
                route_pattern,
                elem["element_key"],
                role_tag=elem["role_tag"],
                attrs=elem["attrs"],
                visible_text=elem["visible_text"],
                bbox=elem["bbox"],
                viewport_hash=_VIEWPORT_HASH,
                locator={"css": elem["selector"]},
            )

        probes: list[str] = []
        for elem in elements:
            query_text = (elem["visible_text"] or elem["attrs"] or elem["role_tag"] or elem["element_key"]).strip()
            if query_text:
                probes.append(query_text[:120])
            if len(probes) >= _MAX_LOOKUP_PROBES:
                break

        if not probes:
            return len(elements), 0.0, 1.0

        timings_ms: list[float] = []
        resolved = 0
        for query_text in probes:
            t0 = time.perf_counter()
            tier0_hit = store.lookup_tier0(
                query_text,
                app_origin=app_origin,
                route_pattern=route_pattern,
                viewport_hash=_VIEWPORT_HASH,
            )
            if tier0_hit is not None:
                resolved += 1
            else:
                hits = store.search(
                    query_text,
                    app_origin=app_origin,
                    route_pattern=route_pattern,
                    viewport_hash=_VIEWPORT_HASH,
                    limit=1,
                )
                if hits:
                    resolved += 1
            timings_ms.append((time.perf_counter() - t0) * 1000.0)

        timings_ms.sort()
        p99_idx = min(len(timings_ms) - 1, max(0, math.ceil(0.99 * len(timings_ms)) - 1))
        p99_ms = round(timings_ms[p99_idx], 4)
        resolution_rate = round(resolved / len(probes), 4)
        return len(elements), p99_ms, resolution_rate


def _resolve_default_ask_pack() -> Callable[..., Any]:
    from fractalpus.jev_adapter import ask_pack

    return ask_pack


def _run_vision_audit(
    vision_mode: str,
    screenshot_path: str | None,
    *,
    pyramid_cls: Any | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Run optional Jev Visual Pyramid inspection without ever crashing or discarding DOM defects."""
    if vision_mode == "dom-only":
        return (
            {
                "skipped": True,
                "mode": "dom-only",
                "status": "skipped",
                "defects_found": 0,
                "cost_usd": 0.0,
            },
            [],
        )

    if screenshot_path is None:
        return (
            {
                "skipped": True,
                "mode": "jev-pyramid",
                "status": "degraded",
                "reason": "no_screenshot_available",
                "defects_found": 0,
                "cost_usd": 0.0,
            },
            [],
        )

    try:
        ask_pack = _resolve_default_ask_pack()
        cls = pyramid_cls if pyramid_cls is not None else JevVisualPyramid
        pyramid = cls(ask_pack_fn=ask_pack)
        result = pyramid.inspect_visual_defects(
            screenshot_path,
            rubric=(
                "Inspect for visual defects: horizontal overflow, element occlusion or overlap, "
                "broken or missing images, zero-size interactive controls, clipped or truncated text, "
                "or layout corruption."
            ),
            budget=VisionSearchBudget(
                max_requests=64,
                max_tiles=64,
                max_cost_usd=50.0,
                max_seconds=180.0,
            ),
        )
    except KillSwitchError:
        raise
    except Exception as exc:
        return (
            {
                "skipped": False,
                "mode": "jev-pyramid",
                "status": "degraded",
                "abstained": True,
                "abstain_reason": "jev_unavailable",
                "error": f"{type(exc).__name__}: {exc}",
                "defects_found": 0,
                "requests_made": 0,
                "cost_usd": 0.0,
                "answered_model": None,
            },
            [],
        )

    vision_defects: list[dict[str, Any]] = []
    for match in result.matches:
        vision_defects.append(
            {
                "kind": match.label or "visual_defect",
                "severity": (match.severity or "warning").lower(),
                "selector": f"tile:{match.tile_id}",
                "element": f"bbox:{list(match.bbox_px)}",
                "detail": f"{match.query} (confidence={match.confidence:.2f}, noul={match.noul:.2f})",
                "source": "jev_vision",
                "bbox_px": list(match.bbox_px),
            }
        )

    status = "abstained" if (result.abstained and not result.matches) else "ok"
    return (
        {
            "skipped": False,
            "mode": "jev-pyramid",
            "status": status,
            "abstained": bool(result.abstained),
            "abstain_reason": result.abstain_reason,
            "defects_found": len(result.matches),
            "requests_made": int(result.requests_made),
            "cost_usd": round(float(result.estimated_cost_usd), 6),
            "answered_model": result.answered_model,
        },
        vision_defects,
    )


def _build_assertions(defects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Summarize deterministic DOM/visual checks as structured assertion records."""
    checks = (
        ("horizontal_overflow", True),
        ("element_occlusion", True),
        ("broken_image", True),
        ("zero_size_control", True),
        ("clipped_text", False),
    )
    assertions: list[dict[str, Any]] = []
    for kind, any_blocks in checks:
        matching = [d for d in defects if d.get("kind") == kind]
        blocking = [
            d for d in matching if str(d.get("severity", "")).lower() in _BLOCKING_SEVERITIES
        ]
        passed = (len(matching) == 0) if any_blocks else (len(blocking) == 0)
        assertions.append(
            {
                "name": kind,
                "passed": passed,
                "defect_count": len(matching),
                "blocking_count": len(blocking),
            }
        )
    return assertions
