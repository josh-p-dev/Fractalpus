"""Hosted Jev Vision and tiered grounding cascade drift resolvers."""

from __future__ import annotations

import copy
import inspect
import time
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from fractalpus.smartscripts._primitives import (
    _canonical_json,
    _sha256_hex,
    _utc_now_iso,
)

from ._facade import _facade_attr
from .anchor_ring_match import resolve_local_anchor_ring_drift
from .anchors import TrajectoryStep
from .constants import (
    DEFAULT_ANCHOR_RING_INNER_MAX_HAMMING,
    DEFAULT_ANCHOR_RING_MIN_CONFIDENCE,
    DEFAULT_ANCHOR_RING_OUTER_MAX_HAMMING,
    DEFAULT_ANCHOR_RING_SIBLING_TOLERANCE_MILLI,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_VISION_EXECUTION_KIND,
    HOSTED_JEV_VISION_MODEL,
)
from .drift_models import (
    DriftResolution,
    DriftSignal,
    HealProvenanceReceipt,
    _estimate_jev_cost_usd,
)
from .playbook import CompiledPlaybook
from .redact import _sanitize_observed_state
from .validation import _apply_anchor_patch


class HostedJevVisionDriftResolver:
    """Escalates single-step anchor drift to the hosted Jev Vision API."""

    def __init__(
        self,
        *,
        vision_client: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        vision_pyramid: Any | None = None,
        model_id: str = HOSTED_JEV_VISION_MODEL,
        resolver_name: str = "hosted_jev_vision_drift_resolver",
    ) -> None:
        self._vision_client = vision_client
        self._vision_pyramid = vision_pyramid
        self.model_id = str(model_id)
        self.resolver_name = str(resolver_name)

    def __call__(
        self,
        signal: DriftSignal,
        step: TrajectoryStep,
        playbook: CompiledPlaybook,
    ) -> DriftResolution:
        if step.sensitive_redacted:
            return DriftResolution(
                resolved=False,
                resolver_name=self.resolver_name,
                resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                model_id=self.model_id,
                reason="blocked_sensitive_redacted",
            )

        payload: dict[str, Any] = {
            "model_id": self.model_id,
            "resolver_kind": HOSTED_JEV_VISION_EXECUTION_KIND,
            "playbook_id": playbook.playbook_id,
            "playbook_version": playbook.version,
            "step_index": step.step_index,
            "modality": step.modality,
            "action": step.action,
            "drift_kind": signal.drift_kind,
            "drift_reason": signal.reason,
            "expected_anchor": _sanitize_observed_state(signal.expected_anchor),
            "observed_state": _sanitize_observed_state(signal.observed_state),
            "pixel_hamming_distance": signal.pixel_hamming_distance,
            "postcondition_violations": list(signal.postcondition_violations),
        }

        t0 = time.perf_counter()
        raw_resp: Mapping[str, Any] | None = None

        if self._vision_client is not None:
            raw_resp = self._vision_client(payload)
        else:
            try:
                from fractalpus.smartscripts import jev_s1_adapter

                raw_resp = jev_s1_adapter.propose_drift_heal(
                    payload,
                    modality=step.modality,
                    step_index=step.step_index,
                    drift_kind=signal.drift_kind,
                    drift_reason=signal.reason,
                    image_input=signal.observed_state.get("image")
                    or signal.observed_state.get("image_path")
                    or signal.observed_state.get("screenshot"),
                    target_query=signal.expected_anchor.get("target_query")
                    or signal.expected_anchor.get("label")
                    or signal.expected_anchor.get("name"),
                    pyramid=self._vision_pyramid,
                    model=self.model_id,
                    emit_receipt=True,
                )
                if isinstance(raw_resp, Mapping) and raw_resp.get("status") not in (None, "ok", "skipped"):
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    in_tok = int(raw_resp.get("input_tokens") or 0)
                    out_tok = int(raw_resp.get("output_tokens") or 0)
                    total_tokens = int(
                        raw_resp["tokens_used"]
                        if raw_resp.get("tokens_used") is not None
                        else (in_tok + out_tok)
                    )
                    cost_usd = (
                        float(raw_resp["estimated_cost_usd"])
                        if raw_resp.get("estimated_cost_usd") is not None
                        else _estimate_jev_cost_usd(in_tok, out_tok)
                    )
                    return DriftResolution(
                        resolved=False,
                        resolver_name=self.resolver_name,
                        resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                        model_id=str(raw_resp.get("model_id") or self.model_id),
                        latency_ms=float(raw_resp.get("latency_ms") or elapsed_ms),
                        tokens_used=total_tokens,
                        estimated_cost_usd=cost_usd,
                        jev_call_id=str(raw_resp.get("call_id") or ""),
                        reason=str(raw_resp.get("reason") or f"jev_status_{raw_resp.get('status')}"),
                    )
            except Exception as exc:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                return DriftResolution(
                    resolved=False,
                    resolver_name=self.resolver_name,
                    resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                    model_id=self.model_id,
                    latency_ms=elapsed_ms,
                    reason=f"jev_s1_adapter_unavailable: {type(exc).__name__}: {exc}",
                )

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if not isinstance(raw_resp, Mapping):
            return DriftResolution(
                resolved=False,
                resolver_name=self.resolver_name,
                resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                model_id=self.model_id,
                latency_ms=elapsed_ms,
                reason="invalid_vision_response",
            )

        in_tokens = int(raw_resp.get("input_tokens") or 0)
        out_tokens = int(raw_resp.get("output_tokens") or 0)
        total_tokens = int(
            raw_resp["tokens_used"]
            if raw_resp.get("tokens_used") is not None
            else (in_tokens + out_tokens)
        )
        if raw_resp.get("estimated_cost_usd") is not None:
            cost_usd = float(raw_resp["estimated_cost_usd"])
        elif in_tokens > 0 or out_tokens > 0:
            cost_usd = _estimate_jev_cost_usd(in_tokens, out_tokens)
        else:
            cost_usd = _estimate_jev_cost_usd(total_tokens, 0)

        latency_ms = float(raw_resp.get("latency_ms") if raw_resp.get("latency_ms") is not None else elapsed_ms)
        call_id = str(raw_resp.get("call_id") or raw_resp.get("jev_call_id") or f"jev-{uuid.uuid4().hex[:12]}")
        effective_model = str(raw_resp.get("model_id") or self.model_id)

        raw_patch = raw_resp.get("anchor_patch")
        if raw_patch is None:
            raw_patch = raw_resp.get("patch")
        if not isinstance(raw_patch, Mapping) or raw_resp.get("resolved") is False:
            receipt_hash = str(
                raw_resp.get("receipt_sha256")
                or raw_resp.get("jev_receipt_sha256")
                or _sha256_hex(
                    _canonical_json(
                        {
                            "call_id": call_id,
                            "model_id": effective_model,
                            "playbook_id": playbook.playbook_id,
                            "resolved": False,
                            "step_index": step.step_index,
                        }
                    )
                )
            )
            return DriftResolution(
                resolved=False,
                resolver_name=self.resolver_name,
                resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                model_id=effective_model,
                latency_ms=latency_ms,
                tokens_used=total_tokens,
                estimated_cost_usd=cost_usd,
                jev_call_id=call_id,
                jev_receipt_sha256=receipt_hash,
                reason=str(raw_resp.get("reason") or "no_anchor_patch_returned"),
            )

        patched_step, patch_diff = _apply_anchor_patch(step, raw_patch)
        receipt_hash = str(
            raw_resp.get("receipt_sha256")
            or raw_resp.get("jev_receipt_sha256")
            or _sha256_hex(
                _canonical_json(
                    {
                        "call_id": call_id,
                        "model_id": effective_model,
                        "patch_diff": patch_diff,
                        "playbook_id": playbook.playbook_id,
                        "step_index": step.step_index,
                    }
                )
            )
        )
        if not patch_diff:
            return DriftResolution(
                resolved=False,
                resolver_name=self.resolver_name,
                resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                model_id=effective_model,
                latency_ms=latency_ms,
                tokens_used=total_tokens,
                estimated_cost_usd=cost_usd,
                jev_call_id=call_id,
                jev_receipt_sha256=receipt_hash,
                reason=str(raw_resp.get("reason") or "empty_anchor_patch"),
            )

        return DriftResolution(
            resolved=True,
            patched_step=patched_step,
            patch_diff=patch_diff,
            resolver_name=self.resolver_name,
            resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
            model_id=effective_model,
            latency_ms=latency_ms,
            tokens_used=total_tokens,
            estimated_cost_usd=cost_usd,
            jev_call_id=call_id,
            jev_receipt_sha256=receipt_hash,
            reason=str(raw_resp.get("reason") or "anchor_patched"),
        )


def _lazy_import_grounding_cascade() -> tuple[dict[str, str], Any | None, Any | None, Exception | None]:
    """Lazily import grounding cascade contract symbols with exact fallback constants."""
    constants: dict[str, str] = {
        "TIER_0_AXTREE": "tier0_axtree",
        "TIER_1_VISUAL_LOCAL": "tier1_visual_local",
        "TIER_2_HOSTED_JEV": "tier2_hosted_jev_vision",
        "EXECUTION_KIND_LOCAL": "local_zero_cost",
        "EXECUTION_KIND_HOSTED_JEV": "hosted_api",
    }
    try:
        from fractalpus.ghost_hands import grounding_cascade as _gc

        for key in list(constants.keys()):
            val = getattr(_gc, key, None)
            if isinstance(val, str) and val:
                constants[key] = val
        target_cls = getattr(_gc, "GroundingTarget", None)
        cascade_cls = getattr(_gc, "TieredGroundingCascade", None)
        return constants, target_cls, cascade_cls, None
    except Exception as exc:
        return constants, None, None, exc


def _extract_result_field(obj: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if isinstance(obj, Mapping) and name in obj:
            return obj[name]
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _invoke_provider(
    provider: Callable[..., Any] | None,
    signal: DriftSignal,
    step: TrajectoryStep,
) -> Any:
    if provider is None:
        return None
    try:
        return provider(signal, step)
    except TypeError:
        return provider()


class GroundingCascadeDriftResolver:
    """Resolves single-step drift via the tiered grounding cascade (Tier 0/1 local -> Tier 2 hosted Jev)."""

    def __init__(
        self,
        *,
        cascade: Any | None = None,
        ax_nodes_provider: Callable[..., Any] | None = None,
        screenshot_provider: Callable[..., Any] | None = None,
        vision_handler: Callable[..., Any] | None = None,
        resolver_name: str = "grounding_cascade_drift_resolver",
        enable_local_anchor_ring: bool = True,
        anchor_ring_min_confidence: float = DEFAULT_ANCHOR_RING_MIN_CONFIDENCE,
        anchor_ring_inner_max_hamming: int = DEFAULT_ANCHOR_RING_INNER_MAX_HAMMING,
        anchor_ring_outer_max_hamming: int = DEFAULT_ANCHOR_RING_OUTER_MAX_HAMMING,
        anchor_ring_sibling_tolerance_milli: int = DEFAULT_ANCHOR_RING_SIBLING_TOLERANCE_MILLI,
    ) -> None:
        self._cascade = cascade
        self._ax_nodes_provider = ax_nodes_provider
        self._screenshot_provider = screenshot_provider
        self._vision_handler = vision_handler
        self.resolver_name = str(resolver_name)
        self.enable_local_anchor_ring = bool(enable_local_anchor_ring)
        self.anchor_ring_min_confidence = float(anchor_ring_min_confidence)
        self.anchor_ring_inner_max_hamming = int(anchor_ring_inner_max_hamming)
        self.anchor_ring_outer_max_hamming = int(anchor_ring_outer_max_hamming)
        self.anchor_ring_sibling_tolerance_milli = int(anchor_ring_sibling_tolerance_milli)

    def _build_target(
        self,
        target_cls: Any | None,
        signal: DriftSignal,
        step: TrajectoryStep,
        playbook: CompiledPlaybook,
    ) -> Any:
        expected = signal.expected_anchor if isinstance(signal.expected_anchor, Mapping) else {}
        desktop = step.desktop_anchor
        browser = step.browser_anchor
        params = step.params if isinstance(step.params, Mapping) else {}

        name = str(
            (desktop.uia_name if desktop and desktop.uia_name else "")
            or (browser.ax_name if browser and browser.ax_name else "")
            or expected.get("name")
            or expected.get("uia_name")
            or expected.get("ax_name")
            or params.get("name")
            or ""
        )
        label = str(
            expected.get("label")
            or (desktop.uia_name if desktop and desktop.uia_name else "")
            or (browser.ax_name if browser and browser.ax_name else "")
            or params.get("label")
            or name
        )
        automation_id = str(
            (desktop.uia_automation_id if desktop and desktop.uia_automation_id else "")
            or expected.get("automation_id")
            or expected.get("uia_automation_id")
            or ""
        )
        css_selector = str(
            (browser.css_selector if browser and browser.css_selector else "")
            or expected.get("css_selector")
            or ""
        )
        role = str(
            (browser.ax_role if browser and browser.ax_role else "")
            or (desktop.uia_control_type if desktop and desktop.uia_control_type else "")
            or expected.get("role")
            or expected.get("ax_role")
            or expected.get("uia_control_type")
            or ""
        )
        query = str(
            expected.get("target_query")
            or expected.get("query")
            or label
            or name
            or css_selector
            or automation_id
            or ""
        )
        expected_bbox = (
            expected.get("expected_bbox")
            if expected.get("expected_bbox") is not None
            else (
                expected.get("bbox")
                if expected.get("bbox") is not None
                else (
                    list(desktop.roi_norm_milli)
                    if desktop is not None and desktop.roi_norm_milli is not None
                    else params.get("expected_bbox")
                )
            )
        )
        expected_dhash_raw = (
            expected.get("expected_dhash")
            or expected.get("pixel_hash_anchor")
            or (desktop.pixel_hash_anchor if desktop and desktop.pixel_hash_anchor else "")
            or (browser.pixel_hash_anchor if browser and browser.pixel_hash_anchor else "")
            or None
        )
        expected_dhash: int | str | None = expected_dhash_raw
        if isinstance(expected_dhash_raw, str):
            stripped_hash = expected_dhash_raw.strip()
            if not stripped_hash:
                expected_dhash = None
            else:
                try:
                    expected_dhash = int(stripped_hash, 16)
                except ValueError:
                    expected_dhash = stripped_hash
        target_id = str(expected.get("target_id") or f"{playbook.playbook_id}:s{step.step_index}")

        candidates: dict[str, Any] = {
            "target_id": target_id,
            "name": name,
            "label": label,
            "query": query,
            "role": role,
            "automation_id": automation_id,
            "css_selector": css_selector,
            "expected_bbox": expected_bbox,
            "expected_dhash": expected_dhash,
        }

        if target_cls is None:
            return candidates

        try:
            sig = inspect.signature(target_cls)
            accepts_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            if accepts_var_kw:
                kwargs = candidates
            else:
                kwargs = {k: v for k, v in candidates.items() if k in sig.parameters}
        except (TypeError, ValueError):
            kwargs = candidates
        return target_cls(**kwargs)

    def _resolve_cascade(
        self,
        cascade_cls: Any | None,
        import_exc: Exception | None,
        local_kind: str,
    ) -> tuple[Any | None, DriftResolution | None]:
        if self._cascade is not None:
            return self._cascade, None
        if cascade_cls is None:
            return None, DriftResolution(
                resolved=False,
                resolver_name=self.resolver_name,
                resolver_kind=local_kind,
                model_id="",
                reason=f"grounding_cascade_unavailable: {import_exc}",
            )
        kwargs: dict[str, Any] = {}
        if self._vision_handler is not None:
            try:
                sig = inspect.signature(cascade_cls)
                accepts_var_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
                if accepts_var_kw or "vision_handler" in sig.parameters:
                    kwargs["vision_handler"] = self._vision_handler
            except (TypeError, ValueError):
                kwargs["vision_handler"] = self._vision_handler
        return cascade_cls(**kwargs), None

    def __call__(
        self,
        signal: DriftSignal,
        step: TrajectoryStep,
        playbook: CompiledPlaybook,
    ) -> DriftResolution:
        lazy_import_fn = _facade_attr("_lazy_import_grounding_cascade", _lazy_import_grounding_cascade)
        constants, target_cls, cascade_cls, import_exc = lazy_import_fn()
        tier_2_hosted_jev = constants["TIER_2_HOSTED_JEV"]
        exec_kind_local = constants["EXECUTION_KIND_LOCAL"]
        exec_kind_hosted_jev = constants["EXECUTION_KIND_HOSTED_JEV"]

        if step.sensitive_redacted:
            return DriftResolution(
                resolved=False,
                resolver_name=self.resolver_name,
                resolver_kind=exec_kind_local,
                model_id="",
                reason="blocked_sensitive_redacted",
            )

        observed = signal.observed_state if isinstance(signal.observed_state, Mapping) else {}
        image_bytes = observed.get("image_bytes")
        if image_bytes is None:
            image_bytes = observed.get("screenshot_bytes")
        if image_bytes is None:
            image_bytes = _invoke_provider(self._screenshot_provider, signal, step)

        # $0 <40ms local multi-scale visual-anchor ring self-healer BEFORE escalating to hosted Jev.
        if (
            self.enable_local_anchor_ring
            and step.desktop_anchor is not None
            and step.desktop_anchor.has_anchor_ring()
        ):
            ring_fn = _facade_attr("resolve_local_anchor_ring_drift", resolve_local_anchor_ring_drift)
            ring_resolution = ring_fn(
                signal,
                step,
                playbook,
                image_bytes=image_bytes if isinstance(image_bytes, (bytes, bytearray)) else None,
                min_confidence=self.anchor_ring_min_confidence,
                inner_max_hamming=self.anchor_ring_inner_max_hamming,
                outer_max_hamming=self.anchor_ring_outer_max_hamming,
                sibling_tolerance_milli=self.anchor_ring_sibling_tolerance_milli,
                resolver_name=self.resolver_name,
            )
            if ring_resolution is not None and ring_resolution.resolved:
                return ring_resolution

        cascade, err_resolution = self._resolve_cascade(cascade_cls, import_exc, exec_kind_local)
        if err_resolution is not None or cascade is None:
            return err_resolution or DriftResolution(
                resolved=False,
                resolver_name=self.resolver_name,
                resolver_kind=exec_kind_local,
                model_id="",
                reason="grounding_cascade_unavailable",
            )

        target = self._build_target(target_cls, signal, step, playbook)

        ax_nodes = observed.get("ax_nodes")
        if ax_nodes is None:
            ax_nodes = _invoke_provider(self._ax_nodes_provider, signal, step)

        is_visual_drift = (
            signal.drift_kind in {"pixel_hash_delta", "visual_drift"}
            or (signal.pixel_hamming_distance is not None and signal.pixel_hamming_distance > 0)
        )
        t0 = time.perf_counter()
        raw_result = cascade.ground(
            target,
            ax_nodes=ax_nodes,
            image_bytes=image_bytes,
            visual_drift_detected=is_visual_drift,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        resolved = bool(
            _extract_result_field(raw_result, "hit", "resolved", "found", "success", default=False)
        )
        tier_used = str(_extract_result_field(raw_result, "tier_used", default="") or "")
        bbox = _extract_result_field(raw_result, "bbox", default=None)
        center = _extract_result_field(raw_result, "center", default=None)
        anchor = _extract_result_field(raw_result, "anchor", default=None)
        raw_exec_kind = str(
            _extract_result_field(raw_result, "execution_kind", "resolver_kind", default="") or ""
        )
        raw_model = str(_extract_result_field(raw_result, "model_id", default="") or "")
        raw_call_id = str(_extract_result_field(raw_result, "call_id", "jev_call_id", default="") or "")
        raw_cost = _extract_result_field(raw_result, "cost_usd_est", "estimated_cost_usd", default=None)
        raw_in_tok = _extract_result_field(raw_result, "input_tokens", default=0)
        raw_out_tok = _extract_result_field(raw_result, "output_tokens", default=0)
        raw_total_tok = _extract_result_field(raw_result, "tokens_used", default=None)
        raw_latency = _extract_result_field(raw_result, "latency_ms", default=None)
        reason = str(_extract_result_field(raw_result, "reason", "fallback_reason", default="") or "")
        receipt_sha256 = str(
            _extract_result_field(raw_result, "receipt_sha256", "jev_receipt_sha256", default="") or ""
        )

        latency_ms = float(raw_latency) if raw_latency is not None else elapsed_ms
        in_tok = int(raw_in_tok) if type(raw_in_tok) is int and raw_in_tok >= 0 else 0
        out_tok = int(raw_out_tok) if type(raw_out_tok) is int and raw_out_tok >= 0 else 0

        is_tier2 = (raw_exec_kind == exec_kind_hosted_jev) or (
            tier_used == tier_2_hosted_jev and raw_exec_kind != exec_kind_local
        )
        if is_tier2:
            resolver_kind = exec_kind_hosted_jev
            model_id = str(raw_model or HOSTED_JEV_MODEL_ID)
            jev_call_id = str(raw_call_id or f"jev-{uuid.uuid4().hex[:12]}")
            if type(raw_total_tok) is int and raw_total_tok >= 0:
                total_tokens = raw_total_tok
            else:
                total_tokens = in_tok + out_tok
            if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and float(raw_cost) >= 0.0:
                cost_usd = float(raw_cost)
            elif in_tok > 0 or out_tok > 0:
                cost_usd = _estimate_jev_cost_usd(in_tok, out_tok)
            else:
                cost_usd = _estimate_jev_cost_usd(total_tokens, 0)
        else:
            resolver_kind = exec_kind_local
            model_id = ""
            jev_call_id = ""
            total_tokens = 0
            cost_usd = 0.0

        patch_diff: dict[str, Any] = {}
        patched_step: TrajectoryStep | None = None
        if resolved:
            if isinstance(anchor, Mapping):
                patched_step, patch_diff = _apply_anchor_patch(step, anchor)
            else:
                patched_step = copy.deepcopy(step)
            recovered_grounding: dict[str, Any] = {}
            if bbox is not None:
                norm_bbox = list(bbox) if isinstance(bbox, tuple) else copy.deepcopy(bbox)
                patch_diff["bbox"] = {"old": None, "new": norm_bbox}
                recovered_grounding["bbox"] = norm_bbox
            if center is not None:
                norm_center = list(center) if isinstance(center, tuple) else copy.deepcopy(center)
                patch_diff["center"] = {"old": None, "new": norm_center}
                recovered_grounding["center"] = norm_center
            if recovered_grounding:
                patched_step.metadata["recovered_grounding"] = recovered_grounding

        if isinstance(raw_result, Mapping):
            grounding_receipt = copy.deepcopy(dict(raw_result))
        elif hasattr(raw_result, "to_dict") and callable(raw_result.to_dict):
            raw_dict = raw_result.to_dict()
            grounding_receipt = copy.deepcopy(dict(raw_dict)) if isinstance(raw_dict, Mapping) else {}
        else:
            grounding_receipt = {
                "resolved": resolved,
                "tier_used": tier_used,
                "execution_kind": resolver_kind,
                "model_id": model_id,
                "call_id": jev_call_id,
                "cost_usd_est": cost_usd,
                "tokens_used": total_tokens,
                "latency_ms": latency_ms,
                "reason": reason,
                "receipt_sha256": receipt_sha256,
            }
            if bbox is not None:
                grounding_receipt["bbox"] = list(bbox) if isinstance(bbox, tuple) else copy.deepcopy(bbox)
            if center is not None:
                grounding_receipt["center"] = list(center) if isinstance(center, tuple) else copy.deepcopy(center)

        if not receipt_sha256:
            receipt_sha256 = _sha256_hex(
                _canonical_json(
                    {
                        "call_id": jev_call_id,
                        "model_id": model_id,
                        "patch_diff": patch_diff,
                        "playbook_id": playbook.playbook_id,
                        "resolved": resolved,
                        "step_index": step.step_index,
                        "tier_used": tier_used,
                    }
                )
            )

        heal_provenance = HealProvenanceReceipt(
            heal_id=f"heal-{uuid.uuid4().hex[:12]}",
            playbook_id=playbook.playbook_id,
            old_version=playbook.version,
            new_version=playbook.version + 1,
            old_playbook_sha256=playbook.playbook_sha256,
            new_playbook_sha256="",
            drifted_step_index=step.step_index,
            drift_kind=signal.drift_kind,
            drift_reason=signal.reason,
            patch_diff=copy.deepcopy(patch_diff),
            resolver_name=self.resolver_name,
            resolver_kind=resolver_kind,
            model_id=model_id,
            jev_call_id=jev_call_id,
            jev_receipt_sha256=receipt_sha256,
            heal_latency_ms=latency_ms,
            heal_tokens_used=total_tokens,
            heal_cost_usd=cost_usd,
            postconditions_reverified=False,
            healed_at_utc=_utc_now_iso(),
        )

        return DriftResolution(
            resolved=resolved,
            patched_step=patched_step,
            patch_diff=patch_diff,
            resolver_name=self.resolver_name,
            resolver_kind=resolver_kind,
            model_id=model_id,
            latency_ms=latency_ms,
            tokens_used=total_tokens,
            estimated_cost_usd=cost_usd,
            jev_call_id=jev_call_id,
            jev_receipt_sha256=receipt_sha256,
            reason=reason or ("grounding_cascade_healed" if resolved else "grounding_cascade_unresolved"),
            tier_used=tier_used,
            grounding_receipt=grounding_receipt,
            heal_provenance=heal_provenance,
        )


__all__ = [
    "HostedJevVisionDriftResolver",
    "_lazy_import_grounding_cascade",
    "_extract_result_field",
    "_invoke_provider",
    "GroundingCascadeDriftResolver",
]
