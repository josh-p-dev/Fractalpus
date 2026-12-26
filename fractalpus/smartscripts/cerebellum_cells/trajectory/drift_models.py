"""Drift signal/resolution models, provenance receipts, and drift detection."""

from __future__ import annotations

import copy
import inspect
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from fractalpus.smartscripts._primitives import (
    _evaluate_condition,
    _strict_equal,
    _utc_now_iso,
)

from ._facade import _facade_attr
from .anchors import TrajectoryStep
from .constants import (
    HOSTED_JEV_VISION_EXECUTION_KIND,
    HOSTED_JEV_VISION_MODEL,
    VALID_DRIFT_KINDS,
    CerebellumError,
    estimate_hosted_jev_cost_usd,
)
from .dhash import compute_dhash_hamming
from .playbook import CompiledPlaybook, StepExecutor
from .redact import _sanitize_observed_state
from .validation import _expected_anchor_dict, _pattern_matches_observed, _require_exact_int


@dataclass
class DriftSignal:
    playbook_id: str
    playbook_version: int
    step_index: int
    modality: str
    drift_kind: str
    reason: str
    expected_anchor: dict[str, Any]
    observed_state: dict[str, Any]
    pixel_hamming_distance: int | None = None
    postcondition_violations: list[str] = field(default_factory=list)
    detected_at_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "playbook_id": str(self.playbook_id),
            "playbook_version": int(self.playbook_version),
            "step_index": int(self.step_index),
            "modality": str(self.modality),
            "drift_kind": str(self.drift_kind),
            "reason": str(self.reason),
            "expected_anchor": copy.deepcopy(self.expected_anchor),
            "observed_state": copy.deepcopy(self.observed_state),
            "pixel_hamming_distance": (
                int(self.pixel_hamming_distance) if self.pixel_hamming_distance is not None else None
            ),
            "postcondition_violations": list(self.postcondition_violations),
            "detected_at_utc": str(self.detected_at_utc),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DriftSignal:
        if not isinstance(data, Mapping):
            raise CerebellumError("DriftSignal must be a mapping")
        raw_dist = data.get("pixel_hamming_distance")
        dist = _require_exact_int(raw_dist, "DriftSignal.pixel_hamming_distance", minimum=0) if raw_dist is not None else None
        return cls(
            playbook_id=str(data["playbook_id"]),
            playbook_version=_require_exact_int(data["playbook_version"], "DriftSignal.playbook_version", minimum=1),
            step_index=_require_exact_int(data["step_index"], "DriftSignal.step_index", minimum=0),
            modality=str(data["modality"]),
            drift_kind=str(data["drift_kind"]),
            reason=str(data.get("reason", "")),
            expected_anchor=copy.deepcopy(dict(data.get("expected_anchor") or {})),
            observed_state=copy.deepcopy(dict(data.get("observed_state") or {})),
            pixel_hamming_distance=dist,
            postcondition_violations=[str(v) for v in (data.get("postcondition_violations") or [])],
            detected_at_utc=str(data.get("detected_at_utc", "")),
        )


@dataclass
class DriftResolution:
    resolved: bool
    patched_step: TrajectoryStep | None = None
    patch_diff: dict[str, Any] = field(default_factory=dict)
    resolver_name: str = ""
    resolver_kind: str = HOSTED_JEV_VISION_EXECUTION_KIND
    model_id: str = HOSTED_JEV_VISION_MODEL
    latency_ms: float = 0.0
    tokens_used: int = 0
    estimated_cost_usd: float = 0.0
    jev_call_id: str = ""
    jev_receipt_sha256: str = ""
    reason: str = ""
    tier_used: str = ""
    grounding_receipt: dict[str, Any] = field(default_factory=dict)
    heal_provenance: HealProvenanceReceipt | dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        raw_prov = self.heal_provenance
        if isinstance(raw_prov, HealProvenanceReceipt):
            prov_dict: dict[str, Any] | None = raw_prov.to_dict()
        elif isinstance(raw_prov, Mapping):
            prov_dict = copy.deepcopy(dict(raw_prov))
        else:
            prov_dict = None
        return {
            "resolved": bool(self.resolved),
            "patched_step": self.patched_step.to_dict() if self.patched_step is not None else None,
            "patch_diff": copy.deepcopy(self.patch_diff),
            "resolver_name": str(self.resolver_name),
            "resolver_kind": str(self.resolver_kind),
            "model_id": str(self.model_id),
            "latency_ms": float(self.latency_ms),
            "tokens_used": int(self.tokens_used),
            "estimated_cost_usd": float(self.estimated_cost_usd),
            "jev_call_id": str(self.jev_call_id),
            "jev_receipt_sha256": str(self.jev_receipt_sha256),
            "reason": str(self.reason),
            "tier_used": str(self.tier_used),
            "grounding_receipt": copy.deepcopy(self.grounding_receipt),
            "heal_provenance": prov_dict,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DriftResolution:
        if not isinstance(data, Mapping):
            raise CerebellumError("DriftResolution must be a mapping")
        raw_step = data.get("patched_step")
        raw_grounding_receipt = data.get("grounding_receipt")
        grounding_receipt = (
            copy.deepcopy(dict(raw_grounding_receipt))
            if isinstance(raw_grounding_receipt, Mapping)
            else {}
        )
        raw_prov = data.get("heal_provenance")
        heal_provenance: HealProvenanceReceipt | dict[str, Any] | None = None
        if isinstance(raw_prov, HealProvenanceReceipt):
            heal_provenance = raw_prov
        elif isinstance(raw_prov, Mapping):
            try:
                heal_provenance = HealProvenanceReceipt.from_dict(raw_prov)
            except (KeyError, ValueError, TypeError):
                heal_provenance = copy.deepcopy(dict(raw_prov))
        return cls(
            resolved=bool(data.get("resolved", False)),
            patched_step=TrajectoryStep.from_dict(raw_step) if raw_step is not None else None,
            patch_diff=copy.deepcopy(dict(data.get("patch_diff") or {})),
            resolver_name=str(data.get("resolver_name", "")),
            resolver_kind=str(data.get("resolver_kind", HOSTED_JEV_VISION_EXECUTION_KIND)),
            model_id=str(data.get("model_id", HOSTED_JEV_VISION_MODEL)),
            latency_ms=float(data.get("latency_ms", 0.0)),
            tokens_used=_require_exact_int(data.get("tokens_used", 0), "DriftResolution.tokens_used", minimum=0),
            estimated_cost_usd=float(data.get("estimated_cost_usd", 0.0)),
            jev_call_id=str(data.get("jev_call_id", "")),
            jev_receipt_sha256=str(data.get("jev_receipt_sha256", "")),
            reason=str(data.get("reason", "")),
            tier_used=str(data.get("tier_used", "")),
            grounding_receipt=grounding_receipt,
            heal_provenance=heal_provenance,
        )


@dataclass
class HealProvenanceReceipt:
    heal_id: str
    playbook_id: str
    old_version: int
    new_version: int
    old_playbook_sha256: str
    new_playbook_sha256: str
    drifted_step_index: int
    drift_kind: str
    drift_reason: str
    patch_diff: dict[str, Any]
    resolver_name: str
    resolver_kind: str
    model_id: str
    jev_call_id: str
    jev_receipt_sha256: str
    heal_latency_ms: float
    heal_tokens_used: int
    heal_cost_usd: float
    postconditions_reverified: bool
    healed_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "heal_id": str(self.heal_id),
            "playbook_id": str(self.playbook_id),
            "old_version": int(self.old_version),
            "new_version": int(self.new_version),
            "old_playbook_sha256": str(self.old_playbook_sha256),
            "new_playbook_sha256": str(self.new_playbook_sha256),
            "drifted_step_index": int(self.drifted_step_index),
            "drift_kind": str(self.drift_kind),
            "drift_reason": str(self.drift_reason),
            "patch_diff": copy.deepcopy(self.patch_diff),
            "resolver_name": str(self.resolver_name),
            "resolver_kind": str(self.resolver_kind),
            "model_id": str(self.model_id),
            "jev_call_id": str(self.jev_call_id),
            "jev_receipt_sha256": str(self.jev_receipt_sha256),
            "heal_latency_ms": float(self.heal_latency_ms),
            "heal_tokens_used": int(self.heal_tokens_used),
            "heal_cost_usd": float(self.heal_cost_usd),
            "postconditions_reverified": bool(self.postconditions_reverified),
            "healed_at_utc": str(self.healed_at_utc),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HealProvenanceReceipt:
        if not isinstance(data, Mapping):
            raise CerebellumError("HealProvenanceReceipt must be a mapping")
        return cls(
            heal_id=str(data["heal_id"]),
            playbook_id=str(data["playbook_id"]),
            old_version=_require_exact_int(data["old_version"], "HealProvenanceReceipt.old_version", minimum=1),
            new_version=_require_exact_int(data["new_version"], "HealProvenanceReceipt.new_version", minimum=1),
            old_playbook_sha256=str(data.get("old_playbook_sha256", "")),
            new_playbook_sha256=str(data.get("new_playbook_sha256", "")),
            drifted_step_index=_require_exact_int(
                data["drifted_step_index"],
                "HealProvenanceReceipt.drifted_step_index",
                minimum=0,
            ),
            drift_kind=str(data.get("drift_kind", "")),
            drift_reason=str(data.get("drift_reason", "")),
            patch_diff=copy.deepcopy(dict(data.get("patch_diff") or {})),
            resolver_name=str(data.get("resolver_name", "")),
            resolver_kind=str(data.get("resolver_kind", HOSTED_JEV_VISION_EXECUTION_KIND)),
            model_id=str(data.get("model_id", HOSTED_JEV_VISION_MODEL)),
            jev_call_id=str(data.get("jev_call_id", "")),
            jev_receipt_sha256=str(data.get("jev_receipt_sha256", "")),
            heal_latency_ms=float(data.get("heal_latency_ms", 0.0)),
            heal_tokens_used=_require_exact_int(
                data.get("heal_tokens_used", 0),
                "HealProvenanceReceipt.heal_tokens_used",
                minimum=0,
            ),
            heal_cost_usd=float(data.get("heal_cost_usd", 0.0)),
            postconditions_reverified=bool(data.get("postconditions_reverified", False)),
            healed_at_utc=str(data.get("healed_at_utc", "")),
        )


DriftResolver = Callable[[DriftSignal, TrajectoryStep, CompiledPlaybook], DriftResolution | None]


def _estimate_jev_cost_usd(input_tokens: int, output_tokens: int) -> float:
    fn = _facade_attr("estimate_hosted_jev_cost_usd", estimate_hosted_jev_cost_usd)
    cost = fn(max(0, input_tokens), max(0, output_tokens))
    return 0.0 if cost is None else float(cost)


def _extract_call_usage(raw: Mapping[str, Any], *, is_jev: bool = False) -> tuple[int, float]:
    raw_in = raw.get("input_tokens")
    raw_out = raw.get("output_tokens")
    in_tok = int(raw_in) if type(raw_in) is int and raw_in >= 0 else 0
    out_tok = int(raw_out) if type(raw_out) is int and raw_out >= 0 else 0
    raw_total = raw.get("tokens_used")
    if type(raw_total) is int and raw_total >= 0:
        total_tok = raw_total
    else:
        total_tok = in_tok + out_tok
    raw_cost = raw.get("estimated_cost_usd")
    if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and float(raw_cost) >= 0.0:
        cost_usd = float(raw_cost)
    elif is_jev:
        if in_tok > 0 or out_tok > 0:
            cost_usd = _estimate_jev_cost_usd(in_tok, out_tok)
        elif total_tok > 0:
            cost_usd = _estimate_jev_cost_usd(total_tok, 0)
        else:
            cost_usd = 0.0
    else:
        cost_usd = 0.0
    return total_tok, cost_usd


def _invoke_system2_escalator(
    escalator: Any,
    step: TrajectoryStep,
    inputs: dict[str, Any],
    outputs: dict[str, Any],
    escalation_ctx: dict[str, Any],
) -> Mapping[str, Any]:
    try:
        sig = inspect.signature(escalator)
    except (TypeError, ValueError):
        sig = None
    if sig is not None:
        params = list(sig.parameters.values())
        accepts_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        positional = [
            p
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if accepts_varargs or len(positional) >= 4:
            raw = escalator(step, inputs, outputs, escalation_ctx)
        else:
            raw = escalator(step, inputs, outputs)
    else:
        try:
            raw = escalator(step, inputs, outputs, escalation_ctx)
        except TypeError:
            raw = escalator(step, inputs, outputs)
    return raw if isinstance(raw, Mapping) else {}


def detect_step_drift(
    step: TrajectoryStep,
    step_result: Mapping[str, Any],
    playbook: CompiledPlaybook,
    context: Mapping[str, Any],
) -> DriftSignal | None:
    """Inspect a step execution result for anchor drift, pixel delta, or postcondition violations."""
    expected_anchor = _expected_anchor_dict(step)
    observed_state = _sanitize_observed_state(step_result)
    now = _utc_now_iso()

    def _signal(
        drift_kind: str,
        reason: str,
        *,
        pixel_dist: int | None = None,
        violations: list[str] | None = None,
    ) -> DriftSignal:
        return DriftSignal(
            playbook_id=playbook.playbook_id,
            playbook_version=playbook.version,
            step_index=step.step_index,
            modality=step.modality,
            drift_kind=drift_kind,
            reason=reason,
            expected_anchor=expected_anchor,
            observed_state=observed_state,
            pixel_hamming_distance=pixel_dist,
            postcondition_violations=list(violations or []),
            detected_at_utc=now,
        )

    if (
        step_result.get("timed_out") is True
        or step_result.get("timeout") is True
        or step_result.get("error_kind") == "timeout"
        or step_result.get("drift_kind") == "timeout"
    ):
        return _signal("timeout", str(step_result.get("error") or "step execution timed out"))

    if (
        step_result.get("selector_found") is False
        or step_result.get("missing_selector") is True
        or step_result.get("drift_kind") == "missing_selector"
    ):
        return _signal("missing_selector", str(step_result.get("error") or "browser selector not found"))

    if (
        step_result.get("uia_node_found") is False
        or step_result.get("missing_uia_node") is True
        or step_result.get("drift_kind") == "missing_uia_node"
    ):
        return _signal("missing_uia_node", str(step_result.get("error") or "desktop UIA node not found"))

    if step_result.get("window_matched") is False or step_result.get("window_mismatch") is True:
        return _signal("window_mismatch", str(step_result.get("error") or "desktop window mismatch"))
    if step.desktop_anchor is not None and step.desktop_anchor.window_title_pattern:
        obs_title = step_result.get("observed_window_title")
        if isinstance(obs_title, str) and not _pattern_matches_observed(
            step.desktop_anchor.window_title_pattern,
            obs_title,
        ):
            return _signal(
                "window_mismatch",
                f"observed window title {obs_title!r} did not match {step.desktop_anchor.window_title_pattern!r}",
            )

    if step_result.get("url_matched") is False or step_result.get("url_mismatch") is True:
        return _signal("url_mismatch", str(step_result.get("error") or "browser URL mismatch"))
    if step.browser_anchor is not None and step.browser_anchor.url_pattern:
        obs_url = step_result.get("observed_url")
        if obs_url is None and isinstance(step_result.get("url"), str):
            obs_url = step_result.get("url")
        if isinstance(obs_url, str) and not _pattern_matches_observed(
            step.browser_anchor.url_pattern,
            obs_url,
        ):
            return _signal(
                "url_mismatch",
                f"observed URL {obs_url!r} did not match {step.browser_anchor.url_pattern!r}",
            )

    observed_hash = step_result.get("observed_pixel_hash")
    if observed_hash is None:
        observed_hash = step_result.get("pixel_hash")
    if isinstance(observed_hash, str) and observed_hash.strip():
        anchor_hash = ""
        max_hamming = 8
        if step.modality == "desktop" and step.desktop_anchor is not None:
            anchor_hash = step.desktop_anchor.pixel_hash_anchor
            max_hamming = step.desktop_anchor.max_pixel_hamming
        elif step.modality == "browser" and step.browser_anchor is not None:
            anchor_hash = step.browser_anchor.pixel_hash_anchor
            max_hamming = step.browser_anchor.max_pixel_hamming
        if anchor_hash:
            dist = compute_dhash_hamming(anchor_hash, observed_hash)
            if dist > max_hamming:
                return _signal(
                    "pixel_hash_delta",
                    f"pixel hash Hamming distance {dist} exceeded max {max_hamming}",
                    pixel_dist=dist,
                )

    if (
        step_result.get("ok") is False
        or step_result.get("succeeded") is False
        or (isinstance(step_result.get("error"), str) and bool(step_result.get("error").strip()))
    ):
        hint = step_result.get("drift_kind")
        kind = str(hint) if isinstance(hint, str) and hint in VALID_DRIFT_KINDS else "execution_error"
        return _signal(kind, str(step_result.get("error") or "step execution failed"))

    if step.modality == "cli" and step.cli_anchor is not None:
        obs_exit = step_result.get("exit_code")
        if type(obs_exit) is int and obs_exit != step.cli_anchor.expected_exit_code:
            return _signal(
                "execution_error",
                f"CLI exit code {obs_exit} != expected {step.cli_anchor.expected_exit_code}",
            )

    violations: list[str] = []

    if step.modality == "browser" and step.browser_anchor is not None and step.browser_anchor.dom_assertion:
        dom_state = step_result.get("dom_state")
        if not isinstance(dom_state, Mapping):
            dom_state = step_result.get("outputs") if isinstance(step_result.get("outputs"), Mapping) else {}
        for key, expected in step.browser_anchor.dom_assertion.items():
            if key == "text_contains":
                haystack = str(dom_state.get("text", step_result.get("dom_text", "")))
                if str(expected) not in haystack:
                    violations.append(f"dom_assertion.text_contains missing {expected!r}")
            elif key not in dom_state:
                violations.append(f"dom_assertion.{key} missing")
            elif not _strict_equal(dom_state[key], expected):
                violations.append(f"dom_assertion.{key}={dom_state[key]!r} != {expected!r}")

    if step.modality == "cli" and step.cli_anchor is not None:
        stdout_text = str(step_result.get("stdout", ""))
        if step.cli_anchor.stdout_contains and step.cli_anchor.stdout_contains not in stdout_text:
            violations.append(f"cli stdout missing substring {step.cli_anchor.stdout_contains!r}")
        if step.cli_anchor.stdout_regex:
            try:
                if re.search(step.cli_anchor.stdout_regex, stdout_text) is None:
                    violations.append(f"cli stdout failed regex {step.cli_anchor.stdout_regex!r}")
            except re.error as exc:
                violations.append(f"invalid cli stdout_regex: {exc}")

    merged_outputs: dict[str, Any] = {}
    if isinstance(context.get("outputs"), Mapping):
        merged_outputs.update(copy.deepcopy(dict(context["outputs"])))
    if isinstance(step_result.get("outputs"), Mapping):
        merged_outputs.update(copy.deepcopy(dict(step_result["outputs"])))
    eval_ctx = {
        "inputs": copy.deepcopy(dict(context["inputs"])) if isinstance(context.get("inputs"), Mapping) else {},
        "outputs": merged_outputs,
    }
    for cond in step.postconditions:
        cond_ok, cond_err = _evaluate_condition(cond, eval_ctx)
        if not cond_ok:
            violations.append(f"{cond.name}: {cond_err}")

    if violations:
        return _signal(
            "postcondition_mismatch",
            "; ".join(violations),
            violations=violations,
        )

    return None


__all__ = [
    "DriftSignal",
    "DriftResolution",
    "HealProvenanceReceipt",
    "DriftResolver",
    "StepExecutor",
    "_extract_call_usage",
    "_estimate_jev_cost_usd",
    "_invoke_system2_escalator",
    "detect_step_drift",
]
