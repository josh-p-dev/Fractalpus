"""Composable SmartScript v2 Hardware Motor Nodes.

Provides pure OS hardware-input motor nodes compatible with ``smartscript.v2``
``DagNode`` (``kind="ghost_hands_act"``) and ``dag_executor.py``:

- ``InputPurityViolationError`` and ``input_purity_gate(node_spec)``: fail-closed
  rejection of CLI subprocesses, ``bpy``, CDP-JS, OSC, and synthetic DOM/API
  shortcuts. Only genuine OS hardware actions (``hw_move``, ``hw_click``,
  ``hw_drag``, ``hw_scroll``, ``hw_type``, ``hw_hotkey``) pass.
- ``DeoptPolicyRequiredError`` and ``DeoptPolicy``: mandatory deoptimization
  contract on every motor node defining visual mismatch, modal interruption,
  human preemption, pixel delta, vision confidence threshold, and escalation
  target (``"vision_s2"``).
- ``HardwareMotorNode`` / ``MotorNodeReceipt`` and composable builders:
  ``hw_move``, ``hw_click``, ``hw_drag``, ``hw_scroll``, ``hw_type``, ``hw_hotkey``.
- ``execute_motor_node(...)``: purity gate + deopt enforcement + preemption
  check + pluggable OS hardware driver dispatch + post-action Vision/pixel-delta
  verification with structured deoptimization receipts.
"""

from __future__ import annotations

import math
import re
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

from fractalpus.smartscripts.dag import DagNode

__all__ = [
    "ALLOWED_HARDWARE_MOTOR_ACTIONS",
    "ALLOWED_MOUSE_BUTTONS",
    "DEFAULT_ESCALATION_TARGET",
    "DefaultOSHardwareDriver",
    "DeoptPolicy",
    "DeoptPolicyRequiredError",
    "HardwareInputDriver",
    "HardwareMotorNode",
    "InputPurityViolationError",
    "MotorNodeReceipt",
    "execute_motor_node",
    "hw_click",
    "hw_drag",
    "hw_hotkey",
    "hw_move",
    "hw_scroll",
    "hw_type",
    "input_purity_gate",
    "verify_motor_node_sequence_purity",
]

ALLOWED_HARDWARE_MOTOR_ACTIONS: frozenset[str] = frozenset(
    {
        "hw_move",
        "hw_click",
        "hw_drag",
        "hw_scroll",
        "hw_type",
        "hw_hotkey",
    }
)

ALLOWED_MOUSE_BUTTONS: frozenset[str] = frozenset({"left", "right", "middle"})

DEFAULT_ESCALATION_TARGET: str = "vision_s2"

_FORBIDDEN_KEY_TOKENS: frozenset[str] = frozenset(
    {
        "subprocess",
        "cli",
        "shell",
        "bash",
        "powershell",
        "cmd",
        "command",
        "bpy",
        "cdp_js",
        "cdp_evaluate",
        "runtime_evaluate",
        "page_evaluate",
        "osc",
        "osc_url",
        "python_osc",
        "dom_click",
        "synthetic_dom",
        "api_shortcut",
        "rest_shortcut",
        "graphql_shortcut",
        "js_eval",
        "eval_js",
        "wm_settext",
        "reaper_renderproject",
        "fluidsynth",
        "curl",
        "wget",
        "api_download",
    }
)

_FORBIDDEN_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("cli_subprocess", re.compile(r"\b(subprocess\.(?:run|popen|call|check_output)|os\.system|popen)\b", re.IGNORECASE)),
    ("bpy", re.compile(r"(?:^|\b)bpy(?:\.[a-z_]+|\b)", re.IGNORECASE)),
    ("headless_app_bypass", re.compile(r"(?:reaper\s+-renderproject|\bfluidsynth\b|blender\s+--background)", re.IGNORECASE)),
    ("wm_message_bypass", re.compile(r"\b(?:wm_settext|sendmessage[aw]?|postmessage[aw]?)\b", re.IGNORECASE)),
    ("network_download_bypass", re.compile(r"\b(?:curl|wget|urllib(?:\.request)?)\b", re.IGNORECASE)),
    ("cdp_js", re.compile(r"(?:runtime\.evaluate|cdp_js|page\.evaluate|cdp\.evaluate|cdp_evaluate)", re.IGNORECASE)),
    ("osc", re.compile(r"(?:osc://|python[-_]osc|\bosc_send\b|\budp_osc\b)", re.IGNORECASE)),
    (
        "synthetic_dom_api",
        re.compile(
            r"(?:synthetic_dom|dom_click|dispatchevent|document\.queryselector|api_shortcut|rest_shortcut|graphql_shortcut|js_eval|eval_js)",
            re.IGNORECASE,
        ),
    ),
)


class InputPurityViolationError(ValueError):
    """Raised when a motor node spec contains a non-hardware shortcut bypass."""


class DeoptPolicyRequiredError(ValueError):
    """Raised when a motor node omits, disables, or invalidates ``deopt_policy``."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_token(raw: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", raw.strip().lower()).strip("_")


def _scan_for_bypass(obj: Any, path: str = "spec") -> None:
    """Recursively reject shortcut bypass keys and values."""
    if isinstance(obj, Mapping):
        for raw_key, value in obj.items():
            key_str = str(raw_key)
            norm_key = _normalize_token(key_str)
            if norm_key in _FORBIDDEN_KEY_TOKENS:
                raise InputPurityViolationError(
                    f"Input purity violation at '{path}.{key_str}': forbidden shortcut key '{key_str}'"
                )
            _scan_for_bypass(value, f"{path}.{key_str}")
    elif isinstance(obj, Sequence) and not isinstance(obj, (str, bytes)):
        for idx, item in enumerate(obj):
            _scan_for_bypass(item, f"{path}[{idx}]")
    elif isinstance(obj, str):
        for category, pattern in _FORBIDDEN_VALUE_PATTERNS:
            if pattern.search(obj):
                raise InputPurityViolationError(
                    f"Input purity violation at '{path}': forbidden {category} bypass in {obj!r}"
                )


def input_purity_gate(node_spec: HardwareMotorNode | DagNode | Mapping[str, Any]) -> str:
    """Validate that ``node_spec`` represents a pure OS hardware motor action.

    Returns the validated action name. Raises ``InputPurityViolationError`` on
    any shortcut bypass (CLI subprocess, ``bpy``, CDP-JS, OSC, synthetic DOM/API)
    or unknown action.
    """
    if isinstance(node_spec, HardwareMotorNode):
        action = node_spec.action
        payload: Mapping[str, Any] = {
            "action": node_spec.action,
            "channel": node_spec.channel,
            "params": node_spec.params,
            "metadata": node_spec.metadata,
        }
    elif isinstance(node_spec, DagNode):
        action = str(node_spec.spec.get("action") or "").strip()
        payload = node_spec.spec
    elif isinstance(node_spec, Mapping):
        raw_action = node_spec.get("action") or node_spec.get("kind") or ""
        action = str(raw_action).strip()
        payload = node_spec
    else:
        raise InputPurityViolationError(
            f"Input purity violation: unsupported node_spec type {type(node_spec).__name__}"
        )

    if action not in ALLOWED_HARDWARE_MOTOR_ACTIONS:
        raise InputPurityViolationError(
            f"Input purity violation: action {action!r} is not a pure OS hardware motor action; "
            f"allowed={sorted(ALLOWED_HARDWARE_MOTOR_ACTIONS)}"
        )

    _scan_for_bypass(payload)
    return action


def verify_motor_node_sequence_purity(
    nodes: Sequence[HardwareMotorNode | DagNode | Mapping[str, Any]],
) -> list[str]:
    """Validate every node in a sequence passes ``input_purity_gate``."""
    actions: list[str] = []
    for node in nodes:
        actions.append(input_purity_gate(node))
    return actions


@dataclass(frozen=True)
class DeoptPolicy:
    """Mandatory deoptimization policy attached to every hardware motor node."""

    on_visual_mismatch: str = "deopt"
    on_modal_interruption: str = "deopt"
    on_human_preemption: str = "deopt"
    min_pixel_delta: float = 0.01
    vision_confidence_threshold: float = 0.75
    escalation_target: str = DEFAULT_ESCALATION_TARGET
    enabled: bool = True

    def __post_init__(self) -> None:
        if self.enabled is not True:
            raise DeoptPolicyRequiredError(
                "deopt_policy must be enabled (enabled=True) on every hardware motor node"
            )
        for field_name in ("on_visual_mismatch", "on_modal_interruption", "on_human_preemption"):
            val = getattr(self, field_name)
            if not isinstance(val, str) or not val.strip():
                raise DeoptPolicyRequiredError(
                    f"deopt_policy.{field_name} must be a non-empty string, got {val!r}"
                )
        if (
            isinstance(self.min_pixel_delta, bool)
            or not isinstance(self.min_pixel_delta, (int, float))
            or not math.isfinite(float(self.min_pixel_delta))
            or float(self.min_pixel_delta) < 0.0
        ):
            raise DeoptPolicyRequiredError(
                f"deopt_policy.min_pixel_delta must be a finite non-negative number, got {self.min_pixel_delta!r}"
            )
        if (
            isinstance(self.vision_confidence_threshold, bool)
            or not isinstance(self.vision_confidence_threshold, (int, float))
            or not math.isfinite(float(self.vision_confidence_threshold))
            or not (0.0 <= float(self.vision_confidence_threshold) <= 1.0)
        ):
            raise DeoptPolicyRequiredError(
                "deopt_policy.vision_confidence_threshold must be a finite number in [0.0, 1.0], "
                f"got {self.vision_confidence_threshold!r}"
            )
        if not isinstance(self.escalation_target, str) or not self.escalation_target.strip():
            raise DeoptPolicyRequiredError(
                f"deopt_policy.escalation_target must be a non-empty string, got {self.escalation_target!r}"
            )

    def to_dag_dict(self) -> dict[str, Any]:
        """Serialize into a ``dag.py``-compatible ``ghost_hands_act`` ``deopt_policy`` dict."""
        return {
            "enabled": True,
            "on_selector_drift": "escalate_multimodal_s2",
            "fallback_vision": True,
            "emit_deopt_bailout": True,
            "on_visual_mismatch": self.on_visual_mismatch,
            "on_modal_interruption": self.on_modal_interruption,
            "on_human_preemption": self.on_human_preemption,
            "min_pixel_delta": float(self.min_pixel_delta),
            "vision_confidence_threshold": float(self.vision_confidence_threshold),
            "escalation_target": self.escalation_target,
        }


def _require_deopt_policy(deopt_policy: DeoptPolicy | None) -> DeoptPolicy:
    if deopt_policy is None:
        raise DeoptPolicyRequiredError(
            "Every hardware motor node requires a mandatory enabled DeoptPolicy"
        )
    if not isinstance(deopt_policy, DeoptPolicy):
        raise DeoptPolicyRequiredError(
            f"deopt_policy must be a DeoptPolicy instance, got {type(deopt_policy).__name__}"
        )
    if not deopt_policy.enabled:
        raise DeoptPolicyRequiredError(
            "deopt_policy must be enabled (enabled=True) on every hardware motor node"
        )
    return deopt_policy


@dataclass(frozen=True)
class HardwareMotorNode:
    """Composable OS hardware input motor node for ``smartscript.v2`` DAGs."""

    node_id: str
    action: str
    params: dict[str, Any]
    deopt_policy: DeoptPolicy
    depends_on: tuple[str, ...] = ()
    channel: str = "send_input"
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.node_id, str) or not self.node_id.strip():
            raise ValueError(f"node_id must be a non-empty string, got {self.node_id!r}")
        if not isinstance(self.channel, str) or not self.channel.strip():
            raise ValueError(f"channel must be a non-empty string, got {self.channel!r}")
        _require_deopt_policy(self.deopt_policy)
        input_purity_gate(
            {
                "action": self.action,
                "channel": self.channel,
                "params": self.params,
                "metadata": self.metadata,
            }
        )

    def to_dag_node(self) -> DagNode:
        """Convert this motor node into a ``smartscript.v2`` ``DagNode``."""
        spec: dict[str, Any] = {
            "action": self.action,
            "channel": self.channel,
            "params": dict(self.params),
            "deopt_policy": self.deopt_policy.to_dag_dict(),
        }
        if self.metadata:
            spec["metadata"] = dict(self.metadata)
        return DagNode(
            id=self.node_id,
            kind="ghost_hands_act",
            depends_on=tuple(self.depends_on),
            spec=spec,
        )


@dataclass
class MotorNodeReceipt:
    """Structured execution receipt emitted by ``execute_motor_node``."""

    node_id: str
    action: str
    status: str
    ok: bool
    deoptimized: bool = False
    deopt_reason: str | None = None
    escalation_target: str | None = None
    pixel_delta: float | None = None
    vision_confidence: float | None = None
    human_preempted: bool = False
    modal_detected: bool = False
    tier_b_paused: bool = False
    latency_ms: float = 0.0
    driver_receipt: dict[str, Any] | None = None
    error: str | None = None
    timestamp_utc: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["latency_ms"] = round(float(self.latency_ms), 4)
        return data


class HardwareInputDriver(Protocol):
    """Protocol for pluggable OS hardware input drivers."""

    def dispatch(self, action: str, params: Mapping[str, Any]) -> Mapping[str, Any]:
        """Dispatch a pure OS hardware input action and return a driver receipt."""


class DefaultOSHardwareDriver:
    """Default adapter for OS hardware input (no-op receipt when headless)."""

    def dispatch(self, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "driver": "default_os_hardware",
            "action": action,
            "params": dict(params),
            "dispatched": True,
            "timestamp_utc": _utc_now_iso(),
        }


def _make_node_id(action: str, node_id: str | None) -> str:
    if node_id is not None:
        return node_id
    return f"{action}_{uuid.uuid4().hex[:8]}"


def _validate_coord(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return int(fval)


def _validate_non_negative_duration(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite non-negative number, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if fval < 0.0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return int(fval)


def hw_move(
    x: int,
    y: int,
    *,
    deopt_policy: DeoptPolicy | None = None,
    node_id: str | None = None,
    depends_on: Sequence[str] = (),
    duration_ms: int = 0,
    metadata: Mapping[str, Any] | None = None,
) -> HardwareMotorNode:
    """Build a pure OS hardware mouse-move motor node."""
    policy = _require_deopt_policy(deopt_policy)
    return HardwareMotorNode(
        node_id=_make_node_id("hw_move", node_id),
        action="hw_move",
        params={
            "x": _validate_coord(x, "x"),
            "y": _validate_coord(y, "y"),
            "duration_ms": _validate_non_negative_duration(duration_ms, "duration_ms"),
        },
        deopt_policy=policy,
        depends_on=tuple(depends_on),
        metadata=dict(metadata or {}),
    )


def hw_click(
    x: int,
    y: int,
    *,
    button: str = "left",
    clicks: int = 1,
    deopt_policy: DeoptPolicy | None = None,
    node_id: str | None = None,
    depends_on: Sequence[str] = (),
    metadata: Mapping[str, Any] | None = None,
) -> HardwareMotorNode:
    """Build a pure OS hardware mouse-click motor node."""
    policy = _require_deopt_policy(deopt_policy)
    norm_button = str(button).strip().lower()
    if norm_button not in ALLOWED_MOUSE_BUTTONS:
        raise ValueError(f"Unsupported mouse button {button!r}; allowed={sorted(ALLOWED_MOUSE_BUTTONS)}")
    if isinstance(clicks, bool) or not isinstance(clicks, int) or clicks < 1:
        raise ValueError(f"clicks must be an integer >= 1, got {clicks!r}")
    return HardwareMotorNode(
        node_id=_make_node_id("hw_click", node_id),
        action="hw_click",
        params={
            "x": _validate_coord(x, "x"),
            "y": _validate_coord(y, "y"),
            "button": norm_button,
            "clicks": clicks,
        },
        deopt_policy=policy,
        depends_on=tuple(depends_on),
        metadata=dict(metadata or {}),
    )


def hw_drag(
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    *,
    button: str = "left",
    deopt_policy: DeoptPolicy | None = None,
    node_id: str | None = None,
    depends_on: Sequence[str] = (),
    duration_ms: int = 120,
    metadata: Mapping[str, Any] | None = None,
) -> HardwareMotorNode:
    """Build a pure OS hardware mouse-drag motor node."""
    policy = _require_deopt_policy(deopt_policy)
    norm_button = str(button).strip().lower()
    if norm_button not in ALLOWED_MOUSE_BUTTONS:
        raise ValueError(f"Unsupported mouse button {button!r}; allowed={sorted(ALLOWED_MOUSE_BUTTONS)}")
    return HardwareMotorNode(
        node_id=_make_node_id("hw_drag", node_id),
        action="hw_drag",
        params={
            "x1": _validate_coord(x1, "x1"),
            "y1": _validate_coord(y1, "y1"),
            "x2": _validate_coord(x2, "x2"),
            "y2": _validate_coord(y2, "y2"),
            "button": norm_button,
            "duration_ms": _validate_non_negative_duration(duration_ms, "duration_ms"),
        },
        deopt_policy=policy,
        depends_on=tuple(depends_on),
        metadata=dict(metadata or {}),
    )


def hw_scroll(
    x: int,
    y: int,
    *,
    dx: int = 0,
    dy: int = -3,
    deopt_policy: DeoptPolicy | None = None,
    node_id: str | None = None,
    depends_on: Sequence[str] = (),
    metadata: Mapping[str, Any] | None = None,
) -> HardwareMotorNode:
    """Build a pure OS hardware scroll motor node."""
    policy = _require_deopt_policy(deopt_policy)
    return HardwareMotorNode(
        node_id=_make_node_id("hw_scroll", node_id),
        action="hw_scroll",
        params={
            "x": _validate_coord(x, "x"),
            "y": _validate_coord(y, "y"),
            "dx": _validate_coord(dx, "dx"),
            "dy": _validate_coord(dy, "dy"),
        },
        deopt_policy=policy,
        depends_on=tuple(depends_on),
        metadata=dict(metadata or {}),
    )


def hw_type(
    text: str,
    *,
    interval_ms: int = 15,
    deopt_policy: DeoptPolicy | None = None,
    node_id: str | None = None,
    depends_on: Sequence[str] = (),
    metadata: Mapping[str, Any] | None = None,
) -> HardwareMotorNode:
    """Build a pure OS hardware keyboard-type motor node."""
    policy = _require_deopt_policy(deopt_policy)
    if not isinstance(text, str):
        raise TypeError(f"text must be a string, got {type(text).__name__}")
    return HardwareMotorNode(
        node_id=_make_node_id("hw_type", node_id),
        action="hw_type",
        params={
            "text": text,
            "interval_ms": _validate_non_negative_duration(interval_ms, "interval_ms"),
        },
        deopt_policy=policy,
        depends_on=tuple(depends_on),
        metadata=dict(metadata or {}),
    )


def hw_hotkey(
    keys: Sequence[str],
    *,
    deopt_policy: DeoptPolicy | None = None,
    node_id: str | None = None,
    depends_on: Sequence[str] = (),
    metadata: Mapping[str, Any] | None = None,
) -> HardwareMotorNode:
    """Build a pure OS hardware hotkey motor node."""
    policy = _require_deopt_policy(deopt_policy)
    if isinstance(keys, (str, bytes)) or not isinstance(keys, Sequence) or len(keys) == 0:
        raise ValueError("keys must be a non-empty sequence of key names")
    key_list: list[str] = []
    for idx, raw_key in enumerate(keys):
        if not isinstance(raw_key, str):
            raise TypeError(f"keys[{idx}] must be a string key name, got {type(raw_key).__name__}")
        if any(ch in raw_key for ch in ("\r", "\n", "\x00")):
            raise ValueError(f"keys[{idx}] must not contain control characters, got {raw_key!r}")
        cleaned = raw_key.strip()
        if not cleaned:
            raise ValueError(f"keys[{idx}] must be a non-empty valid key name, got {raw_key!r}")
        key_list.append(cleaned)
    return HardwareMotorNode(
        node_id=_make_node_id("hw_hotkey", node_id),
        action="hw_hotkey",
        params={"keys": key_list},
        deopt_policy=policy,
        depends_on=tuple(depends_on),
        metadata=dict(metadata or {}),
    )


def execute_motor_node(
    node: HardwareMotorNode,
    *,
    driver: HardwareInputDriver | None = None,
    post_check: Callable[[HardwareMotorNode, Mapping[str, Any]], Mapping[str, Any]] | None = None,
    preemption_check: Callable[[], bool] | None = None,
) -> MotorNodeReceipt:
    """Execute a ``HardwareMotorNode`` with purity gate, preemption, and deopt checks."""
    started = time.perf_counter()

    # 1. Enforce purity gate and mandatory enabled deopt_policy.
    input_purity_gate(node)
    policy = _require_deopt_policy(node.deopt_policy)

    # 2. Pre-dispatch human preemption check.
    if preemption_check is not None and bool(preemption_check()):
        return MotorNodeReceipt(
            node_id=node.node_id,
            action=node.action,
            status="deoptimized",
            ok=False,
            deoptimized=True,
            deopt_reason="human_preemption",
            escalation_target=policy.escalation_target,
            human_preempted=True,
            latency_ms=(time.perf_counter() - started) * 1000.0,
        )

    # 3. Dispatch to OS hardware input driver.
    active_driver: HardwareInputDriver = driver if driver is not None else DefaultOSHardwareDriver()
    try:
        raw_driver_receipt = active_driver.dispatch(node.action, node.params)
        driver_receipt = dict(raw_driver_receipt) if isinstance(raw_driver_receipt, Mapping) else {"result": raw_driver_receipt}
    except Exception as exc:  # noqa: BLE001 - return structured error receipt for any driver failure
        return MotorNodeReceipt(
            node_id=node.node_id,
            action=node.action,
            status="error",
            ok=False,
            error=f"{type(exc).__name__}: {exc}",
            latency_ms=(time.perf_counter() - started) * 1000.0,
        )

    # 4. Propagate Tier B pause reported by driver receipt.
    if driver_receipt.get("tier_b_paused") is True or driver_receipt.get("status") == "tier_b_paused":
        return MotorNodeReceipt(
            node_id=node.node_id,
            action=node.action,
            status="tier_b_paused",
            ok=False,
            deoptimized=True,
            deopt_reason="tier_b_pause",
            escalation_target=policy.escalation_target,
            tier_b_paused=True,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            driver_receipt=driver_receipt,
        )

    # 5. Post-dispatch human preemption check.
    if preemption_check is not None and bool(preemption_check()):
        return MotorNodeReceipt(
            node_id=node.node_id,
            action=node.action,
            status="deoptimized",
            ok=False,
            deoptimized=True,
            deopt_reason="human_preemption",
            escalation_target=policy.escalation_target,
            human_preempted=True,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            driver_receipt=driver_receipt,
        )

    # 5. Optional post-action Vision / pixel-delta verification.
    pixel_delta: float | None = None
    vision_confidence: float | None = None
    modal_detected = False
    if post_check is not None:
        check_res = dict(post_check(node, driver_receipt))
        raw_delta = check_res.get("pixel_delta")
        if isinstance(raw_delta, (int, float)) and not isinstance(raw_delta, bool):
            pixel_delta = float(raw_delta)
        raw_conf = check_res.get("vision_confidence")
        if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
            vision_confidence = float(raw_conf)
        modal_detected = bool(
            check_res.get("modal_detected") or check_res.get("modal_interruption")
        )
        if bool(check_res.get("tier_b_paused")) or check_res.get("status") == "tier_b_paused":
            return MotorNodeReceipt(
                node_id=node.node_id,
                action=node.action,
                status="tier_b_paused",
                ok=False,
                deoptimized=True,
                deopt_reason="tier_b_pause",
                escalation_target=policy.escalation_target,
                pixel_delta=pixel_delta,
                vision_confidence=vision_confidence,
                modal_detected=modal_detected,
                tier_b_paused=True,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                driver_receipt=driver_receipt,
            )
        if bool(check_res.get("human_preempted")):
            return MotorNodeReceipt(
                node_id=node.node_id,
                action=node.action,
                status="deoptimized",
                ok=False,
                deoptimized=True,
                deopt_reason="human_preemption",
                escalation_target=policy.escalation_target,
                pixel_delta=pixel_delta,
                vision_confidence=vision_confidence,
                human_preempted=True,
                modal_detected=modal_detected,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                driver_receipt=driver_receipt,
            )
        if modal_detected:
            return MotorNodeReceipt(
                node_id=node.node_id,
                action=node.action,
                status="deoptimized",
                ok=False,
                deoptimized=True,
                deopt_reason="modal_interruption",
                escalation_target=policy.escalation_target,
                pixel_delta=pixel_delta,
                vision_confidence=vision_confidence,
                modal_detected=True,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                driver_receipt=driver_receipt,
            )
        if (
            bool(check_res.get("visual_mismatch"))
            or (
                pixel_delta is not None
                and (not math.isfinite(pixel_delta) or pixel_delta < policy.min_pixel_delta)
            )
            or (
                vision_confidence is not None
                and (
                    not math.isfinite(vision_confidence)
                    or vision_confidence < policy.vision_confidence_threshold
                )
            )
            or check_res.get("ok") is False
        ):
            return MotorNodeReceipt(
                node_id=node.node_id,
                action=node.action,
                status="deoptimized",
                ok=False,
                deoptimized=True,
                deopt_reason="visual_mismatch",
                escalation_target=policy.escalation_target,
                pixel_delta=pixel_delta,
                vision_confidence=vision_confidence,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                driver_receipt=driver_receipt,
            )

    return MotorNodeReceipt(
        node_id=node.node_id,
        action=node.action,
        status="ok",
        ok=True,
        pixel_delta=pixel_delta,
        vision_confidence=vision_confidence,
        latency_ms=(time.perf_counter() - started) * 1000.0,
        driver_receipt=driver_receipt,
    )
