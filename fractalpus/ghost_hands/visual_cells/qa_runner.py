"""End-to-end visual QA runner pipeline."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.errors import BlockedOriginError
from fractalpus.ghost_hands.visual_cells.capture_backends import (
    _capture_static_fallback,
    _capture_with_playwright,
)
from fractalpus.ghost_hands.visual_cells.capture_constants import (
    _BLOCKING_SEVERITIES,
    _VALID_VISION_MODES,
    DEFAULT_CAPTURE_CODEC,
    DEFAULT_CAPTURE_QUALITY,
    DEFAULT_CAPTURE_TTL_HOURS,
    DEFAULT_RING_BUFFER_MAX_BYTES,
)
from fractalpus.ghost_hands.visual_cells.capture_paths import (
    _safe_telemetry_digest,
    resolve_visual_qa_capture_root,
    validate_private_capture_path,
    write_capture_metadata,
)
from fractalpus.ghost_hands.visual_cells.capture_ring_buffer import (
    enforce_capture_ring_buffer,
)
from fractalpus.ghost_hands.visual_cells.capture_target import (
    _atomic_write_text,
    _validate_and_resolve_target,
    _write_trace,
)
from fractalpus.ghost_hands.visual_cells.effects import (
    _assert_kill_switch_clear,
    _emit_visual_decision_effect,
)
from fractalpus.ghost_hands.visual_cells.element_audit import (
    _build_assertions,
    _index_and_benchmark_elements,
    _run_vision_audit,
)


def run_visual_qa(
    *,
    target: str,
    out_path: str | Path | None = None,
    db_path: str | Path | None = None,
    trace_path: str | Path | None = None,
    ghost_hands_bin: str | Path | None = None,
    vision_mode: str = "jev-pyramid",
    kill_switch_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    screenshot_format: str | None = None,
    jpeg_quality: int = DEFAULT_CAPTURE_QUALITY,
    max_ring_buffer_bytes: int = DEFAULT_RING_BUFFER_MAX_BYTES,
    ttl_hours: float = DEFAULT_CAPTURE_TTL_HOURS,
) -> dict[str, Any]:
    """Run the real v3 Visual-QA pipeline against a local file or loopback HTTP(S) target."""
    _ = ghost_hands_bin  # Reserved for compatibility with caller contract.
    target_digest = _safe_telemetry_digest(target)
    run_receipt_fallback = f"vqa_run:{_safe_telemetry_digest(f'{target}:{vision_mode}')}"

    try:
        # 1. Fail-closed validation BEFORE launching Playwright or touching files.
        _assert_kill_switch_clear(kill_switch_path=kill_switch_path, repo_root=repo_root)
        if not isinstance(vision_mode, str) or vision_mode not in _VALID_VISION_MODES:
            raise ValueError(
                f"Unsupported vision_mode: {vision_mode!r}. Expected one of {sorted(_VALID_VISION_MODES)}."
            )
        navigate_url, app_origin, route_pattern, resolved_file = _validate_and_resolve_target(
            target, repo_root=repo_root
        )

        t_start = time.perf_counter()
        start_ns = time.time_ns()

        # 2. Private capture containment & Option B codec resolution BEFORE launching Playwright.
        effective_repo_root = (
            repo_root
            if (repo_root is not None and (Path(repo_root) / ".git").exists())
            else None
        )
        norm_fmt = screenshot_format.strip().lower() if isinstance(screenshot_format, str) else None
        if out_path is None:
            capture_root = resolve_visual_qa_capture_root(repo_root=effective_repo_root)
            codec = "png" if norm_fmt == "png" else DEFAULT_CAPTURE_CODEC
            sha12 = hashlib.sha256(target.strip().encode("utf-8")).hexdigest()[:12]
            screenshot_file = capture_root / f"{sha12}{'.png' if codec == 'png' else '.jpg'}"
            validate_private_capture_path(screenshot_file, repo_root=effective_repo_root)
        else:
            validate_private_capture_path(out_path, repo_root=effective_repo_root)
            out_p = Path(out_path)
            out_suffix = out_p.suffix.lower()
            if norm_fmt in {"jpeg", "jpg"}:
                codec = "jpeg"
                screenshot_file = out_p.with_suffix(".jpg")
            elif norm_fmt == "png":
                codec = "png"
                screenshot_file = out_p.with_suffix(".png")
            elif out_suffix in {".jpg", ".jpeg"}:
                codec = "jpeg"
                screenshot_file = out_p
            elif out_suffix in {".json", ".png"}:
                codec = "png"
                screenshot_file = out_p.with_suffix(".png")
            else:
                codec = DEFAULT_CAPTURE_CODEC
                screenshot_file = out_p.with_suffix(".jpg")
            validate_private_capture_path(screenshot_file, repo_root=effective_repo_root)
            capture_root = screenshot_file.parent

        # 3. Real visual capture via Playwright headless Chromium (+ clean static fallback).
        screenshot_path: str | None = None
        screenshot_sha256: str | None = None
        screenshot_meta_path: str | None = None
        capture_backend = "playwright"
        try:
            screenshot_path, screenshot_sha256, audit_payload = _capture_with_playwright(
                navigate_url,
                screenshot_file,
                codec=codec,
                quality=jpeg_quality,
            )
            meta_path, _ = write_capture_metadata(
                screenshot_file,
                capture_root=capture_root,
                codec=codec,
                quality=jpeg_quality if codec == "jpeg" else None,
                max_ring_buffer_bytes=max_ring_buffer_bytes,
                ttl_hours=ttl_hours,
                sha256=screenshot_sha256,
            )
            screenshot_meta_path = str(meta_path)
            enforce_capture_ring_buffer(
                capture_root,
                max_bytes=max_ring_buffer_bytes,
                ttl_hours=ttl_hours,
            )
        except BlockedOriginError:
            raise
        except Exception as exc:
            capture_backend = "static_html_fallback"
            screenshot_path = None
            screenshot_sha256 = None
            screenshot_meta_path = None
            audit_payload = _capture_static_fallback(
                navigate_url,
                resolved_file,
                playwright_error=f"{type(exc).__name__}: {exc}",
            )

        defects: list[dict[str, Any]] = list(audit_payload.get("defects", []))
        elements: list[dict[str, Any]] = list(audit_payload.get("elements", []))
        fetch_error = audit_payload.get("fetch_error")
        if fetch_error:
            defects.append(
                {
                    "kind": "capture_error",
                    "severity": "error",
                    "selector": "document",
                    "element": target,
                    "detail": f"Failed to load target: {fetch_error}",
                    "source": "dom_geometry",
                }
            )

        # 4. ElementStore BM25F indexing & lookup latency measurement.
        elements_indexed, element_store_p99_ms, zero_dollar_rate = _index_and_benchmark_elements(
            elements,
            db_path=db_path,
            app_origin=app_origin,
            route_pattern=route_pattern,
        )
        if fetch_error:
            zero_dollar_rate = 0.0

        # 5. Optional Jev Vision Pyramid inspection (never crashes or discards DOM defects).
        vision_audit, vision_defects = _run_vision_audit(vision_mode, screenshot_path)
        defects.extend(vision_defects)

        assertions = _build_assertions(defects)
        if fetch_error:
            assertions.append(
                {
                    "name": "capture_succeeded",
                    "passed": False,
                    "defect_count": 1,
                    "blocking_count": 1,
                    "detail": fetch_error,
                }
            )
        else:
            assertions.append(
                {
                    "name": "capture_succeeded",
                    "passed": True,
                    "defect_count": 0,
                    "blocking_count": 0,
                }
            )
        blocking_defects = [
            d for d in defects if str(d.get("severity", "")).lower() in _BLOCKING_SEVERITIES
        ]
        ok = len(blocking_defects) == 0

        dom_audit: dict[str, Any] = {
            "capture_backend": capture_backend,
            "viewport": audit_payload.get("viewport"),
            "document_scroll": audit_payload.get("document_scroll"),
            "defect_count": sum(1 for d in defects if d.get("source") != "jev_vision"),
            "blocking_count": sum(
                1
                for d in defects
                if d.get("source") != "jev_vision"
                and str(d.get("severity", "")).lower() in _BLOCKING_SEVERITIES
            ),
            "elements_found": len(elements),
        }
        if capture_backend == "static_html_fallback":
            dom_audit["fallback_reason"] = audit_payload.get("fallback_reason")
            if audit_payload.get("fetch_error"):
                dom_audit["fetch_error"] = audit_payload["fetch_error"]

        trace_path_str: str | None = None
        if trace_path is not None:
            trace_file = Path(trace_path)
            _write_trace(trace_file, target_label=route_pattern, ok=ok, start_ns=start_ns)
            trace_path_str = str(trace_file)

        out_path_str: str | None = str(Path(out_path)) if out_path is not None else None
        latency_ms = round((time.perf_counter() - t_start) * 1000.0, 2)

        result: dict[str, Any] = {
            "ok": ok,
            "target": target,
            "vision_mode": vision_mode,
            "capture_backend": capture_backend,
            "screenshot_path": screenshot_path,
            "screenshot_sha256": screenshot_sha256,
            "screenshot_codec": codec,
            "screenshot_meta_path": screenshot_meta_path,
            "capture_root": str(capture_root),
            "defects": defects,
            "assertions": assertions,
            "elements_indexed": elements_indexed,
            "element_store_p99_ms": element_store_p99_ms,
            "zero_dollar_local_resolution_rate": zero_dollar_rate,
            "dom_audit": dom_audit,
            "vision_audit": vision_audit,
            "trace_path": trace_path_str,
            "out_path": out_path_str,
            "latency_ms": latency_ms,
        }

        if out_path is not None and Path(out_path).resolve(strict=False) != screenshot_file.resolve(strict=False):
            _atomic_write_text(
                Path(out_path),
                json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
            )
    except Exception as exc:
        _emit_visual_decision_effect(
            organ_id="fractalpus.ghost_hands.visual_qa_runner",
            action="run_visual_qa",
            consumer_id="fractalpus.ghost_hands.visual_qa_runner",
            activation_mechanism="visual_qa_pipeline_audit",
            before=f"target={target_digest}:mode={vision_mode}",
            after=f"exception:{type(exc).__name__}",
            receipt_id=run_receipt_fallback,
            effective=False,
            crash_count=1,
            detail={
                "reason_code": "exception",
                "error_type": type(exc).__name__,
                "target_digest": target_digest,
            },
        )
        raise

    _emit_visual_decision_effect(
        organ_id="fractalpus.ghost_hands.visual_qa_runner",
        action="run_visual_qa",
        consumer_id="fractalpus.ghost_hands.visual_qa_runner",
        activation_mechanism="visual_qa_pipeline_audit",
        before=f"target={target_digest}:mode={vision_mode}",
        after=f"ok={ok}:backend={capture_backend}:defects={len(defects)}",
        receipt_id=(
            f"vqa_run:{screenshot_sha256[:12]}"
            if screenshot_sha256
            else run_receipt_fallback
        ),
        effective=bool(ok),
        crash_count=0,
        detail={
            "capture_backend": capture_backend,
            "blocking_defects": len(blocking_defects),
            "elements_indexed": elements_indexed,
            "target_digest": target_digest,
        },
    )
    return result
