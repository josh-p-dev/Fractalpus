"""Layer 2 anchor and unified action trajectory schema dataclasses."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Mapping

from fractalpus.smartscripts._primitives import SkillCondition

from ._facade import _facade_attr
from .constants import (
    CerebellumError,
    HOSTED_JEV_VISION_MODEL,
    VALID_HYBRID_NODE_TIERS,
)
from .validation import (
    _normalize_executable,
    _require_exact_int,
    _validate_pixel_hash_anchor,
    _validate_roi_norm_milli,
    _validate_sibling_offsets,
)


@dataclass
class DesktopAnchor:
    window_title_pattern: str = ""
    process_name: str = ""
    app_id: str = ""
    uia_automation_id: str = ""
    uia_name: str = ""
    uia_control_type: str = ""
    uia_path: list[str] = field(default_factory=list)
    pixel_hash_anchor: str = ""
    roi_norm_milli: tuple[int, int, int, int] | None = None
    max_pixel_hamming: int = 8
    inner_ring_dhash: str = ""
    outer_ring_dhash: str = ""
    sibling_offsets: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.roi_norm_milli = _validate_roi_norm_milli(self.roi_norm_milli)
        self.max_pixel_hamming = _require_exact_int(
            self.max_pixel_hamming, "DesktopAnchor.max_pixel_hamming", minimum=0
        )
        self.uia_path = [str(p) for p in self.uia_path]
        self.inner_ring_dhash = _validate_pixel_hash_anchor(self.inner_ring_dhash)
        self.outer_ring_dhash = _validate_pixel_hash_anchor(self.outer_ring_dhash)
        self.sibling_offsets = _validate_sibling_offsets(self.sibling_offsets)

    def has_anchor_ring(self) -> bool:
        return bool(
            self.inner_ring_dhash
            or self.outer_ring_dhash
            or (self.pixel_hash_anchor and self.roi_norm_milli is not None)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_title_pattern": str(self.window_title_pattern),
            "process_name": str(self.process_name),
            "app_id": str(self.app_id),
            "uia_automation_id": str(self.uia_automation_id),
            "uia_name": str(self.uia_name),
            "uia_control_type": str(self.uia_control_type),
            "uia_path": list(self.uia_path),
            "pixel_hash_anchor": str(self.pixel_hash_anchor),
            "roi_norm_milli": list(self.roi_norm_milli) if self.roi_norm_milli is not None else None,
            "max_pixel_hamming": int(self.max_pixel_hamming),
            "inner_ring_dhash": str(self.inner_ring_dhash),
            "outer_ring_dhash": str(self.outer_ring_dhash),
            "sibling_offsets": copy.deepcopy(self.sibling_offsets),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DesktopAnchor:
        if not isinstance(data, Mapping):
            raise CerebellumError("DesktopAnchor must be a mapping")
        return cls(
            window_title_pattern=str(data.get("window_title_pattern", "")),
            process_name=str(data.get("process_name", "")),
            app_id=str(data.get("app_id", "")),
            uia_automation_id=str(data.get("uia_automation_id", "")),
            uia_name=str(data.get("uia_name", "")),
            uia_control_type=str(data.get("uia_control_type", "")),
            uia_path=[str(p) for p in (data.get("uia_path") or [])],
            pixel_hash_anchor=str(data.get("pixel_hash_anchor", "")),
            roi_norm_milli=data.get("roi_norm_milli"),
            max_pixel_hamming=data.get("max_pixel_hamming", 8),
            inner_ring_dhash=str(data.get("inner_ring_dhash", "")),
            outer_ring_dhash=str(data.get("outer_ring_dhash", "")),
            sibling_offsets=data.get("sibling_offsets"),
        )


@dataclass
class BrowserAnchor:
    url_pattern: str = ""
    css_selector: str = ""
    ax_role: str = ""
    ax_name: str = ""
    data_testid: str = ""
    dom_assertion: dict[str, Any] = field(default_factory=dict)
    pixel_hash_anchor: str = ""
    max_pixel_hamming: int = 8

    def __post_init__(self) -> None:
        self.max_pixel_hamming = _require_exact_int(
            self.max_pixel_hamming, "BrowserAnchor.max_pixel_hamming", minimum=0
        )
        if not isinstance(self.dom_assertion, Mapping):
            raise CerebellumError("BrowserAnchor.dom_assertion must be a mapping")
        self.dom_assertion = copy.deepcopy(dict(self.dom_assertion))

    def to_dict(self) -> dict[str, Any]:
        return {
            "url_pattern": str(self.url_pattern),
            "css_selector": str(self.css_selector),
            "ax_role": str(self.ax_role),
            "ax_name": str(self.ax_name),
            "data_testid": str(self.data_testid),
            "dom_assertion": copy.deepcopy(self.dom_assertion),
            "pixel_hash_anchor": str(self.pixel_hash_anchor),
            "max_pixel_hamming": int(self.max_pixel_hamming),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BrowserAnchor:
        if not isinstance(data, Mapping):
            raise CerebellumError("BrowserAnchor must be a mapping")
        return cls(
            url_pattern=str(data.get("url_pattern", "")),
            css_selector=str(data.get("css_selector", "")),
            ax_role=str(data.get("ax_role", "")),
            ax_name=str(data.get("ax_name", "")),
            data_testid=str(data.get("data_testid", "")),
            dom_assertion=copy.deepcopy(dict(data.get("dom_assertion") or {})),
            pixel_hash_anchor=str(data.get("pixel_hash_anchor", "")),
            max_pixel_hamming=data.get("max_pixel_hamming", 8),
        )


@dataclass
class CliAnchor:
    argv: list[str] = field(default_factory=list)
    cwd_pattern: str = ""
    expected_exit_code: int = 0
    stdout_contains: str = ""
    stdout_regex: str = ""

    def __post_init__(self) -> None:
        self.argv = [str(arg) for arg in self.argv]
        self.expected_exit_code = _require_exact_int(
            self.expected_exit_code, "CliAnchor.expected_exit_code"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "argv": list(self.argv),
            "cwd_pattern": str(self.cwd_pattern),
            "expected_exit_code": int(self.expected_exit_code),
            "stdout_contains": str(self.stdout_contains),
            "stdout_regex": str(self.stdout_regex),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CliAnchor:
        if not isinstance(data, Mapping):
            raise CerebellumError("CliAnchor must be a mapping")
        return cls(
            argv=[str(arg) for arg in (data.get("argv") or [])],
            cwd_pattern=str(data.get("cwd_pattern", "")),
            expected_exit_code=data.get("expected_exit_code", 0),
            stdout_contains=str(data.get("stdout_contains", "")),
            stdout_regex=str(data.get("stdout_regex", "")),
        )


@dataclass
class SubPlaybookAnchor:
    """Declarative invocation anchor for composing a sealed child SmartScript."""

    target_playbook_id: str
    target_version: int | None = None
    target_sha256: str = ""
    input_bindings: dict[str, Any] = field(default_factory=dict)
    output_namespace: str = ""
    max_recursion_depth: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.target_playbook_id, str) or not self.target_playbook_id.strip():
            raise CerebellumError("SubPlaybookAnchor.target_playbook_id must be a non-empty string")
        self.target_playbook_id = self.target_playbook_id.strip()
        if self.target_version is not None:
            self.target_version = _require_exact_int(
                self.target_version,
                "SubPlaybookAnchor.target_version",
                minimum=1,
            )
        if not isinstance(self.target_sha256, str):
            raise CerebellumError(
                f"SubPlaybookAnchor.target_sha256 must be a string, got {type(self.target_sha256).__name__}"
            )
        self.target_sha256 = self.target_sha256.strip().lower()
        if not isinstance(self.input_bindings, Mapping):
            raise CerebellumError("SubPlaybookAnchor.input_bindings must be a mapping")
        self.input_bindings = copy.deepcopy(dict(self.input_bindings))
        if not isinstance(self.output_namespace, str):
            raise CerebellumError("SubPlaybookAnchor.output_namespace must be a string")
        self.output_namespace = self.output_namespace.strip()
        if self.max_recursion_depth is not None:
            self.max_recursion_depth = _require_exact_int(
                self.max_recursion_depth,
                "SubPlaybookAnchor.max_recursion_depth",
                minimum=1,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_playbook_id": str(self.target_playbook_id),
            "target_version": int(self.target_version) if self.target_version is not None else None,
            "target_sha256": str(self.target_sha256),
            "input_bindings": copy.deepcopy(self.input_bindings),
            "output_namespace": str(self.output_namespace),
            "max_recursion_depth": int(self.max_recursion_depth) if self.max_recursion_depth is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SubPlaybookAnchor:
        if not isinstance(data, Mapping):
            raise CerebellumError("SubPlaybookAnchor must be a mapping")
        raw_bindings = data.get("input_bindings")
        if raw_bindings is None:
            bindings: dict[str, Any] = {}
        elif isinstance(raw_bindings, Mapping):
            bindings = copy.deepcopy(dict(raw_bindings))
        else:
            raise CerebellumError("SubPlaybookAnchor.input_bindings must be a mapping")
        return cls(
            target_playbook_id=data.get("target_playbook_id", ""),
            target_version=data.get("target_version"),
            target_sha256=data.get("target_sha256", ""),
            input_bindings=bindings,
            output_namespace=data.get("output_namespace", ""),
            max_recursion_depth=data.get("max_recursion_depth", None),
        )


@dataclass
class HybridNodeAnchor:
    """Anchor describing a 3-tier hybrid execution node (local / hosted Jev / System-2)."""

    node_tier: str
    prompt_template: str = ""
    expected_schema: dict[str, Any] = field(default_factory=dict)
    confidence_threshold: float = 0.80
    model_id: str = HOSTED_JEV_VISION_MODEL
    fallback_to_system2: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.node_tier, str) or self.node_tier not in VALID_HYBRID_NODE_TIERS:
            raise CerebellumError(
                f"Invalid HybridNodeAnchor.node_tier {self.node_tier!r}; "
                f"expected one of {sorted(VALID_HYBRID_NODE_TIERS)}"
            )
        if not isinstance(self.prompt_template, str):
            raise CerebellumError(
                f"HybridNodeAnchor.prompt_template must be a string, got {type(self.prompt_template).__name__}"
            )
        if not isinstance(self.expected_schema, Mapping):
            raise CerebellumError("HybridNodeAnchor.expected_schema must be a mapping")
        self.expected_schema = copy.deepcopy(dict(self.expected_schema))
        if isinstance(self.confidence_threshold, bool) or not isinstance(
            self.confidence_threshold, (int, float)
        ):
            raise CerebellumError(
                f"HybridNodeAnchor.confidence_threshold must be a non-bool number in 0.0..1.0, "
                f"got {self.confidence_threshold!r}"
            )
        conf = float(self.confidence_threshold)
        if not (0.0 <= conf <= 1.0):
            raise CerebellumError(
                f"HybridNodeAnchor.confidence_threshold must be in 0.0..1.0, got {conf}"
            )
        self.confidence_threshold = conf
        if not isinstance(self.model_id, str):
            raise CerebellumError(
                f"HybridNodeAnchor.model_id must be a string, got {type(self.model_id).__name__}"
            )
        self.model_id = self.model_id.strip() or HOSTED_JEV_VISION_MODEL
        if type(self.fallback_to_system2) is not bool:
            raise CerebellumError(
                f"HybridNodeAnchor.fallback_to_system2 must be a bool, got {self.fallback_to_system2!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_tier": str(self.node_tier),
            "prompt_template": str(self.prompt_template),
            "expected_schema": copy.deepcopy(self.expected_schema),
            "confidence_threshold": float(self.confidence_threshold),
            "model_id": str(self.model_id),
            "fallback_to_system2": bool(self.fallback_to_system2),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HybridNodeAnchor:
        if not isinstance(data, Mapping):
            raise CerebellumError("HybridNodeAnchor must be a mapping")
        raw_schema = data.get("expected_schema")
        if raw_schema is None:
            schema: dict[str, Any] = {}
        elif isinstance(raw_schema, Mapping):
            schema = copy.deepcopy(dict(raw_schema))
        else:
            raise CerebellumError("HybridNodeAnchor.expected_schema must be a mapping")
        raw_fallback = data.get("fallback_to_system2", True)
        if type(raw_fallback) is not bool:
            raise CerebellumError(
                f"HybridNodeAnchor.fallback_to_system2 must be a bool, got {raw_fallback!r}"
            )
        return cls(
            node_tier=data.get("node_tier", ""),
            prompt_template=data.get("prompt_template", ""),
            expected_schema=schema,
            confidence_threshold=data.get("confidence_threshold", 0.80),
            model_id=data.get("model_id", HOSTED_JEV_VISION_MODEL),
            fallback_to_system2=raw_fallback,
        )


@dataclass
class TrajectoryStep:
    step_index: int
    modality: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    desktop_anchor: DesktopAnchor | None = None
    browser_anchor: BrowserAnchor | None = None
    cli_anchor: CliAnchor | None = None
    sub_playbook_anchor: SubPlaybookAnchor | None = None
    hybrid_anchor: HybridNodeAnchor | None = None
    preconditions: list[SkillCondition] = field(default_factory=list)
    postconditions: list[SkillCondition] = field(default_factory=list)
    expected_outputs: dict[str, Any] = field(default_factory=dict)
    outputs: dict[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0
    tokens_used: int = 0
    succeeded: bool = True
    sensitive_redacted: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def structural_signature(self) -> dict[str, Any]:
        sig: dict[str, Any] = {
            "modality": str(self.modality),
            "action": str(self.action),
            "param_keys": sorted(str(k) for k in self.params.keys()),
            "postcondition_shapes": sorted(
                [
                    str(cond.field_path),
                    "equals" if cond.operator == "eq" else str(cond.operator),
                ]
                for cond in self.postconditions
            ),
        }
        if self.desktop_anchor is not None:
            sig["desktop_anchor"] = {
                "process_name": str(self.desktop_anchor.process_name),
                "app_id": str(self.desktop_anchor.app_id),
                "uia_automation_id": str(self.desktop_anchor.uia_automation_id),
                "uia_control_type": str(self.desktop_anchor.uia_control_type),
                "uia_name": str(self.desktop_anchor.uia_name),
                "uia_path": list(self.desktop_anchor.uia_path),
                "has_window_title_pattern": bool(self.desktop_anchor.window_title_pattern),
            }
        else:
            sig["desktop_anchor"] = None

        if self.browser_anchor is not None:
            sig["browser_anchor"] = {
                "css_selector": str(self.browser_anchor.css_selector),
                "ax_role": str(self.browser_anchor.ax_role),
                "ax_name": str(self.browser_anchor.ax_name),
                "data_testid": str(self.browser_anchor.data_testid),
                "dom_assertion_keys": sorted(str(k) for k in self.browser_anchor.dom_assertion.keys()),
                "has_url_pattern": bool(self.browser_anchor.url_pattern),
            }
        else:
            sig["browser_anchor"] = None

        if self.cli_anchor is not None:
            from .normalization import _compute_argv_shape

            compute_shape = _facade_attr("_compute_argv_shape", _compute_argv_shape)
            argv = self.cli_anchor.argv
            sig["cli_anchor"] = {
                "executable": _normalize_executable(argv[0]) if argv else "",
                "argv_shape": compute_shape(argv[1:]) if len(argv) > 1 else [],
                "expected_exit_code": int(self.cli_anchor.expected_exit_code),
                "has_cwd_pattern": bool(self.cli_anchor.cwd_pattern),
            }
        else:
            sig["cli_anchor"] = None

        if self.sub_playbook_anchor is not None:
            sig["sub_playbook_anchor"] = {
                "target_playbook_id": str(self.sub_playbook_anchor.target_playbook_id),
                "target_version": (
                    int(self.sub_playbook_anchor.target_version)
                    if self.sub_playbook_anchor.target_version is not None
                    else None
                ),
                "target_sha256": str(self.sub_playbook_anchor.target_sha256),
                "input_binding_keys": sorted(str(k) for k in self.sub_playbook_anchor.input_bindings.keys()),
                "output_namespace": str(self.sub_playbook_anchor.output_namespace),
            }

        if self.hybrid_anchor is not None:
            sig["hybrid_anchor"] = {
                "node_tier": str(self.hybrid_anchor.node_tier),
                "model_id": str(self.hybrid_anchor.model_id),
                "expected_schema_keys": sorted(str(k) for k in self.hybrid_anchor.expected_schema.keys()),
                "has_prompt_template": bool(self.hybrid_anchor.prompt_template),
                "fallback_to_system2": bool(self.hybrid_anchor.fallback_to_system2),
            }

        return sig

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": int(self.step_index),
            "modality": str(self.modality),
            "action": str(self.action),
            "params": copy.deepcopy(self.params),
            "desktop_anchor": self.desktop_anchor.to_dict() if self.desktop_anchor is not None else None,
            "browser_anchor": self.browser_anchor.to_dict() if self.browser_anchor is not None else None,
            "cli_anchor": self.cli_anchor.to_dict() if self.cli_anchor is not None else None,
            "sub_playbook_anchor": (
                self.sub_playbook_anchor.to_dict() if self.sub_playbook_anchor is not None else None
            ),
            "hybrid_anchor": self.hybrid_anchor.to_dict() if self.hybrid_anchor is not None else None,
            "preconditions": [cond.to_dict() for cond in self.preconditions],
            "postconditions": [cond.to_dict() for cond in self.postconditions],
            "expected_outputs": copy.deepcopy(self.expected_outputs),
            "outputs": copy.deepcopy(self.outputs),
            "latency_ms": float(self.latency_ms),
            "tokens_used": int(self.tokens_used),
            "succeeded": bool(self.succeeded),
            "sensitive_redacted": bool(self.sensitive_redacted),
            "metadata": copy.deepcopy(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TrajectoryStep:
        if not isinstance(data, Mapping):
            raise CerebellumError("TrajectoryStep must be a mapping")
        raw_desktop = data.get("desktop_anchor")
        raw_browser = data.get("browser_anchor")
        raw_cli = data.get("cli_anchor")
        raw_sub_playbook = data.get("sub_playbook_anchor")
        raw_hybrid = data.get("hybrid_anchor")
        return cls(
            step_index=_require_exact_int(data["step_index"], "TrajectoryStep.step_index", minimum=0),
            modality=str(data["modality"]),
            action=str(data["action"]),
            params=copy.deepcopy(dict(data.get("params") or {})),
            desktop_anchor=DesktopAnchor.from_dict(raw_desktop) if raw_desktop is not None else None,
            browser_anchor=BrowserAnchor.from_dict(raw_browser) if raw_browser is not None else None,
            cli_anchor=CliAnchor.from_dict(raw_cli) if raw_cli is not None else None,
            sub_playbook_anchor=(
                SubPlaybookAnchor.from_dict(raw_sub_playbook) if raw_sub_playbook is not None else None
            ),
            hybrid_anchor=HybridNodeAnchor.from_dict(raw_hybrid) if raw_hybrid is not None else None,
            preconditions=[SkillCondition.from_dict(dict(c)) for c in (data.get("preconditions") or [])],
            postconditions=[SkillCondition.from_dict(dict(c)) for c in (data.get("postconditions") or [])],
            expected_outputs=copy.deepcopy(dict(data.get("expected_outputs") or {})),
            outputs=copy.deepcopy(dict(data.get("outputs") or {})),
            latency_ms=float(data.get("latency_ms", 0.0)),
            tokens_used=_require_exact_int(data.get("tokens_used", 0), "TrajectoryStep.tokens_used", minimum=0),
            succeeded=bool(data.get("succeeded", True)),
            sensitive_redacted=bool(data.get("sensitive_redacted", False)),
            metadata=copy.deepcopy(dict(data.get("metadata") or {})),
        )


@dataclass
class ActionTrajectory:
    trajectory_id: str
    workflow_name: str
    steps: list[TrajectoryStep]
    inputs: dict[str, Any] = field(default_factory=dict)
    outputs: dict[str, Any] = field(default_factory=dict)
    verified: bool = True
    provenance: str = "live_execution"
    source_tier: str = "system2_llm"
    session_id: str = ""
    total_latency_ms: float = 0.0
    total_tokens: int = 0
    timestamp_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def normalize(self) -> ActionTrajectory:
        from .normalization import normalize_trajectory

        fn = _facade_attr("normalize_trajectory", normalize_trajectory)
        return fn(self)

    def fingerprint(self) -> str:
        from .normalization import compute_trajectory_fingerprint

        fn = _facade_attr("compute_trajectory_fingerprint", compute_trajectory_fingerprint)
        return fn(self)

    def is_verified_deterministic(self) -> bool:
        return (
            type(self.verified) is bool
            and self.verified is True
            and len(self.steps) > 0
            and all(type(step.succeeded) is bool and step.succeeded is True for step in self.steps)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "trajectory_id": str(self.trajectory_id),
            "workflow_name": str(self.workflow_name),
            "steps": [step.to_dict() for step in self.steps],
            "inputs": copy.deepcopy(self.inputs),
            "outputs": copy.deepcopy(self.outputs),
            "verified": bool(self.verified),
            "provenance": str(self.provenance),
            "source_tier": str(self.source_tier),
            "session_id": str(self.session_id),
            "total_latency_ms": float(self.total_latency_ms),
            "total_tokens": int(self.total_tokens),
            "timestamp_utc": str(self.timestamp_utc),
            "metadata": copy.deepcopy(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ActionTrajectory:
        if not isinstance(data, Mapping):
            raise CerebellumError("ActionTrajectory must be a mapping")
        return cls(
            trajectory_id=str(data["trajectory_id"]),
            workflow_name=str(data["workflow_name"]),
            steps=[TrajectoryStep.from_dict(s) for s in (data.get("steps") or [])],
            inputs=copy.deepcopy(dict(data.get("inputs") or {})),
            outputs=copy.deepcopy(dict(data.get("outputs") or {})),
            verified=bool(data.get("verified", True)),
            provenance=str(data.get("provenance", "live_execution")),
            source_tier=str(data.get("source_tier", "system2_llm")),
            session_id=str(data.get("session_id", "")),
            total_latency_ms=float(data.get("total_latency_ms", 0.0)),
            total_tokens=_require_exact_int(data.get("total_tokens", 0), "ActionTrajectory.total_tokens", minimum=0),
            timestamp_utc=str(data.get("timestamp_utc", "")),
            metadata=copy.deepcopy(dict(data.get("metadata") or {})),
        )


__all__ = [
    "DesktopAnchor",
    "BrowserAnchor",
    "CliAnchor",
    "SubPlaybookAnchor",
    "HybridNodeAnchor",
    "TrajectoryStep",
    "ActionTrajectory",
]
