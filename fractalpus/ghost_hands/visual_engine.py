"""Canonical VisualVerificationEngine — unified visual verification facade.

Decomposed via Strangler-Fig into cohesive single-responsibility cells under
``fractalpus.ghost_hands.visual_cells``. Re-exports every public and internal
symbol for 100% API and monkeypatch compatibility.
"""

from __future__ import annotations

from typing import Any

# ruff: noqa: F401
from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.defect_emitter import (
    append_defect_jsonl,
    build_dogfood_defect_record,
)
from fractalpus.ghost_hands.errors import BlockedOriginError, KillSwitchError
from fractalpus.ghost_hands.grounding_cascade import EXECUTION_KIND_LOCAL
from fractalpus.ghost_hands.jev_vision_pyramid import (
    JevVisualPyramid,
    VisionSearchBudget,
    compute_dhash_64,
    dhash_hamming_distance,
    encode_png_rgb,
    generate_overlapping_tiles,
    load_png_rgb,
)
from fractalpus.ghost_hands.native_bridge import NativeBridge, normalize_origin
from fractalpus.ghost_hands.native_probe import probe_rust_dxgi_ghost_hands
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    validate_private_output_dir,
)
from fractalpus.ghost_hands.trace_validator import serialize_trace_v1
from fractalpus.ghost_hands.visual_cells.ab_assertions import (
    _extract_session_errors,
    _no_duplicate_keys_hook,
    _normalize_verdict,
    load_blind_assertions,
    load_journey,
)
from fractalpus.ghost_hands.visual_cells.ab_cli import (
    _build_arg_parser,
    _classify_cli_error,
    ab_diff_main,
    run_ab_diff,
)
from fractalpus.ghost_hands.visual_cells.ab_compare import (
    compare_tab_snapshots,
)
from fractalpus.ghost_hands.visual_cells.ab_constants import (
    _ALLOWED_ASSERTION_KEYS,
    _ALLOWED_CHECK_NAMES,
    _ALLOWED_TOP_LEVEL_KEYS,
    _DOM_STATE_JS,
    _SUPPORTED_JOURNEY_ACTIONS,
    _VISIBILITY_JS,
    DEFAULT_JOURNEY,
    SCHEMA_VERSION,
    ABDiffReceipt,
    RunnerCallback,
    TabSnapshot,
)
from fractalpus.ghost_hands.visual_cells.ab_journey import _run_live_two_tab
from fractalpus.ghost_hands.visual_cells.ab_journey import (
    _run_tab_journey as _cell_run_tab_journey,
)
from fractalpus.ghost_hands.visual_cells.capture_backends import (
    _capture_static_fallback,
    _capture_with_playwright,
    _LoopbackOnlyRedirectHandler,
    _StaticHtmlFallbackParser,
)
from fractalpus.ghost_hands.visual_cells.capture_constants import (
    _BLOCKING_SEVERITIES,
    _CAPTURE_IMAGE_SUFFIXES,
    _DOM_AUDIT_JS,
    _EXPLICIT_SCHEME_RE,
    _FALLBACK_ROLES,
    _FALLBACK_TAGS,
    _KILL_SWITCH_TRUE_VALUES,
    _MAX_INDEXED_ELEMENTS,
    _MAX_LOOKUP_PROBES,
    _SKIP_TEXT_TAGS,
    _VALID_VISION_MODES,
    _VIEWPORT_HASH,
    _VIEWPORT_HEIGHT,
    _VIEWPORT_WIDTH,
    _WINDOWS_DRIVE_RE,
    CAPTURE_META_SCHEMA_VERSION,
    DEFAULT_CAPTURE_CODEC,
    DEFAULT_CAPTURE_QUALITY,
    DEFAULT_CAPTURE_TTL_HOURS,
    DEFAULT_RING_BUFFER_MAX_BYTES,
    CaptureContainmentError,
)
from fractalpus.ghost_hands.visual_cells.capture_paths import (
    _is_same_or_relative,
    _normalize_for_compare,
    _parse_iso_ts,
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
    _is_loopback_host,
    _slugify,
    _validate_and_resolve_target,
    _write_trace,
)
from fractalpus.ghost_hands.visual_cells.diff_metrics import (
    compute_image_diff_metrics,
)
from fractalpus.ghost_hands.visual_cells.effects import (
    _DEFAULT_ALLOWED_ORIGINS,
    _assert_kill_switch_clear,
    _emit_ab_diff_decision_effect,
    _emit_ghost_hands_decision_effect,
    _emit_visual_decision_effect,
    _verify_zero_stealth_consent,
)
from fractalpus.ghost_hands.visual_cells.element_audit import (
    _build_assertions,
    _index_and_benchmark_elements,
    _resolve_default_ask_pack,
    _run_vision_audit,
)
from fractalpus.ghost_hands.visual_cells.engine import (
    VisualVerificationEngine as _BaseVisualVerificationEngine,
)
from fractalpus.ghost_hands.visual_cells.gate_cli import (
    format_visual_gate_error,
    run_cli_auto_pr_visual_reflex,
    run_cli_visual_qa,
    run_visual_pr_gate,
    run_visual_pr_gate_safe,
)
from fractalpus.ghost_hands.visual_cells.image_decode import (
    _decode_image_rgb_fast,
    _decode_image_rgb_from_bytes,
    _decode_pil_rgb,
    _is_uniform_rgb,
    _load_image_rgb_any,
    _read_raw_bytes,
    _rgb_buffers_equal,
    _rgb_to_rgba_bytes,
    load_ppm_rgb,
)
from fractalpus.ghost_hands.visual_cells.models import (
    _BROKEN_LINK_RE,
    _JPEG_MAGIC,
    _PNG_MAGIC,
    IMMUTABLE_WALLS,
    MODEL_SLUG_JEV_1_16_0,
    SEMVER_3_0_0,
    R7OracleResult,
    TileDiffResult,
    VisualPrGateConfig,
    VisualPrReceipt,
)
from fractalpus.ghost_hands.visual_cells.pr_gate import (
    VisualPrGate,
)
from fractalpus.ghost_hands.visual_cells.qa_runner import (
    run_visual_qa,
)
from fractalpus.ghost_hands.visual_cells.r7_oracle import (
    _collect_digests,
    _extract_receipt_fields,
    _get_receipt_attr,
    append_jev_outcome,
    verify_r7_before_after,
)
from fractalpus.ghost_hands.visual_cells.svg_and_dom import (
    _DomSkeletonParser,
    _parse_color_hex,
    check_svg_structural_invariants,
    diff_html_snapshots,
    rasterize_svg_to_rgb,
)
from fractalpus.ghost_hands.visual_cells.tile_metrics import (
    _compute_tile_dhash_64_from_luma_2d,
    _compute_tile_dhash_64_from_pil,
    _compute_tile_dhash_hamming,
    _compute_tile_metrics,
    _estimate_roi_shift,
    _extract_tile_luma,
    _ncc_ssim,
    _valid_roi_shifts,
)
from fractalpus.ghost_hands.visual_cells.tile_metrics_np import (
    _compute_tile_metrics_np,
    _estimate_roi_shift_np,
    _rgb_to_luma_np,
)
from fractalpus.ghost_hands.visual_cells.tile_metrics_pil import (
    _compute_tile_metrics_pil,
    _estimate_roi_shift_pil,
    _pil_diff_mad,
    _rgb_to_luma_pil,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    HOSTED_JEV_VISION_EXECUTION_KIND,
)


async def _run_tab_journey(*args: Any, **kwargs: Any) -> TabSnapshot:
    """Delegate to ``ab_journey._run_tab_journey`` honoring facade ``compute_dhash_64``."""
    kwargs.setdefault("dhash_fn", compute_dhash_64)
    return await _cell_run_tab_journey(*args, **kwargs)


class VisualVerificationEngine(_BaseVisualVerificationEngine):
    """Canonical facade class honoring monkeypatches applied to ``visual_engine`` globals."""

    def ab_diff(self, **kwargs: Any) -> Any:
        call_kwargs = dict(kwargs)
        ops_dir = call_kwargs.pop("ops_dir", None)
        self.assert_kill_switch_clear(ops_dir)
        return run_ab_diff(**call_kwargs)

    def pr_gate(self, **kwargs: Any) -> Any:
        call_kwargs = dict(kwargs)
        ops_dir = call_kwargs.pop("ops_dir", None)
        self.assert_kill_switch_clear(ops_dir)
        return run_visual_pr_gate(**call_kwargs)

    def pr_gate_safe(self, **kwargs: Any) -> Any:
        call_kwargs = dict(kwargs)
        ops_dir = call_kwargs.pop("ops_dir", None)
        self.assert_kill_switch_clear(ops_dir)
        return run_visual_pr_gate_safe(**call_kwargs)

    def visual_qa(self, **kwargs: Any) -> Any:
        call_kwargs = dict(kwargs)
        ops_dir = call_kwargs.pop("ops_dir", None)
        self.assert_kill_switch_clear(ops_dir)
        return run_visual_qa(**call_kwargs)

    def verify_r7(self, **kwargs: Any) -> Any:
        return verify_r7_before_after(**kwargs)


__all__ = [
    "DEFAULT_JOURNEY",
    "SCHEMA_VERSION",
    "ABDiffReceipt",
    "TabSnapshot",
    "_build_arg_parser",
    "ab_diff_main",
    "compare_tab_snapshots",
    "load_blind_assertions",
    "load_journey",
    "run_ab_diff",
]

if __name__ == "__main__":
    raise SystemExit(ab_diff_main())
