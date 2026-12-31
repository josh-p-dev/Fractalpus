"""Cross-platform Ghost Hands backend protocol, Windows native adapter, and router."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from fractalpus.ghost_hands.desktop_matrix import DesktopTier, InputActionKind, detect_desktop_capabilities
from fractalpus.ghost_hands.errors import AuthGateError, GhostHandsError, KillSwitchError, PermissionDeniedError
from fractalpus.ghost_hands.gta1_grounding_judge import (
    MonitorDpiGeometry,
    RoiNormMilli,
    px_box_to_roi_norm_milli,
    roi_norm_milli_to_px_box,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError, validate_private_capture_path
from fractalpus.ghost_hands.tier_policy import ActionTier, PolicyDecision, TierPolicy
from fractalpus.octopus_ledger.emitter import record_organ_activation

ORGAN_ID = "fractalpus.ghost_hands.backends"
SUPPORTED_PLATFORMS: tuple[str, ...] = ("windows", "linux", "macos")
RunnerFn = Callable[[Sequence[str]], Any]
WhichFn = Callable[[str], str | None]

_PLATFORM_ALIASES: dict[str, str] = {
    "win32": "windows",
    "win": "windows",
    "windows": "windows",
    "linux": "linux",
    "linux2": "linux",
    "darwin": "macos",
    "mac": "macos",
    "macos": "macos",
    "osx": "macos",
}
_DEFAULT_KILL_SWITCH_REL = Path(".ops") / "ghost_hands_kill_switch"
_DEFAULT_RUNNER_TIMEOUT = 10.0


@dataclass(frozen=True)
class SubprocessResult:
    """Normalized result from a safe argv-only subprocess invocation."""
    returncode: int
    stdout: str = ""
    stderr: str = ""
    def to_dict(self) -> dict[str, Any]:
        return {"returncode": self.returncode, "stdout": self.stdout, "stderr": self.stderr}

@dataclass(frozen=True)
class PlatformCapabilityReport:
    """Probed runtime capabilities for a platform backend."""
    platform: str
    backend_name: str
    session_type: str
    available: bool
    display_server: str
    accessibility_available: bool
    capture_available: bool
    actuation_available: bool
    isolated_session_available: bool
    tools: dict[str, bool]
    notes: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform, "backend_name": self.backend_name,
            "session_type": self.session_type, "available": self.available,
            "display_server": self.display_server, "accessibility_available": self.accessibility_available,
            "capture_available": self.capture_available, "actuation_available": self.actuation_available,
            "isolated_session_available": self.isolated_session_available,
            "tools": dict(self.tools), "notes": list(self.notes), "metadata": dict(self.metadata),
        }

@dataclass(frozen=True)
class AccessibilityNode:
    """Immutable accessibility tree node with optional DPI-normalized ROI."""
    node_id: str
    role: str
    name: str
    bounds_px: tuple[int, int, int, int]
    roi_norm_milli: RoiNormMilli | None = None
    enabled: bool = True
    focused: bool = False
    pid: int | None = None
    attributes: dict[str, Any] = field(default_factory=dict)
    children: tuple[AccessibilityNode, ...] = ()
    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id, "role": self.role, "name": self.name,
            "bounds_px": list(self.bounds_px),
            "roi_norm_milli": self.roi_norm_milli.to_dict() if self.roi_norm_milli is not None else None,
            "enabled": self.enabled, "focused": self.focused, "pid": self.pid,
            "attributes": dict(self.attributes), "children": [c.to_dict() for c in self.children],
        }

@dataclass(frozen=True)
class AccessibilityTreeSnapshot:
    """Snapshot of a platform accessibility tree."""
    platform: str
    backend_name: str
    root_name: str
    nodes: tuple[AccessibilityNode, ...]
    raw_format: str = "structured"
    captured_utc: str = ""
    notes: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform, "backend_name": self.backend_name,
            "root_name": self.root_name, "nodes": [n.to_dict() for n in self.nodes],
            "raw_format": self.raw_format, "captured_utc": self.captured_utc,
            "notes": list(self.notes), "metadata": dict(self.metadata),
        }

@dataclass(frozen=True)
class IsolatedSessionPlan:
    """Execution plan for launching an isolated desktop/display session."""
    platform: str
    backend_name: str
    tier: str
    strategy: str
    display_id: str
    command: tuple[str, ...]
    env_overrides: dict[str, str] = field(default_factory=dict)
    available: bool = False
    notes: tuple[str, ...] = ()
    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform, "backend_name": self.backend_name,
            "tier": self.tier, "strategy": self.strategy, "display_id": self.display_id,
            "command": list(self.command), "env_overrides": dict(self.env_overrides),
            "available": self.available, "notes": list(self.notes),
        }

@dataclass(frozen=True)
class CaptureReceipt:
    """Receipt describing a dry-run or executed private screen capture."""
    platform: str
    backend_name: str
    ok: bool
    output_path: str | None
    command: tuple[str, ...]
    strategy: str
    window_id: str | int | None = None
    dry_run: bool = False
    width_px: int | None = None
    height_px: int | None = None
    backing_scale: float = 1.0
    notes: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform, "backend_name": self.backend_name, "ok": self.ok,
            "output_path": self.output_path, "command": list(self.command),
            "strategy": self.strategy, "window_id": self.window_id, "dry_run": self.dry_run,
            "width_px": self.width_px, "height_px": self.height_px,
            "backing_scale": self.backing_scale, "notes": list(self.notes),
            "metadata": dict(self.metadata), "error": self.error,
        }

@dataclass(frozen=True)
class ActuationReceipt:
    """Receipt describing a policy-checked dry-run or dispatched input action."""
    platform: str
    backend_name: str
    ok: bool
    action: str
    target: str
    tier: str
    allowed: bool
    dispatched: bool
    dry_run: bool = False
    command: tuple[str, ...] = ()
    policy_rule_id: str = ""
    reason: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform, "backend_name": self.backend_name, "ok": self.ok,
            "action": self.action, "target": self.target, "tier": self.tier,
            "allowed": self.allowed, "dispatched": self.dispatched, "dry_run": self.dry_run,
            "command": list(self.command), "policy_rule_id": self.policy_rule_id,
            "reason": self.reason, "metadata": dict(self.metadata), "error": self.error,
        }

@dataclass(frozen=True)
class BackendSelfTestResult:
    """Aggregate result of a backend's non-destructive self-test suite."""
    platform: str
    backend_name: str
    ok: bool
    checks: dict[str, bool]
    errors: tuple[str, ...] = ()
    capability_report: PlatformCapabilityReport | None = None
    isolated_session_plan: IsolatedSessionPlan | None = None
    decision_contract: dict[str, Any] = field(default_factory=dict)
    decision_effect: dict[str, Any] = field(default_factory=dict)
    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform, "backend_name": self.backend_name, "ok": self.ok,
            "checks": dict(self.checks), "errors": list(self.errors),
            "capability_report": self.capability_report.to_dict() if self.capability_report else None,
            "isolated_session_plan": self.isolated_session_plan.to_dict() if self.isolated_session_plan else None,
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
        }


@runtime_checkable
class GhostHandsPlatformBackend(Protocol):
    """Unified contract implemented by Windows, Linux, and macOS backends."""

    @property
    def platform(self) -> str: ...
    @property
    def backend_name(self) -> str: ...
    def probe_capabilities(self) -> PlatformCapabilityReport: ...
    def inspect_accessibility_tree(self, target: str | int | None = None, *, monitor: MonitorDpiGeometry | None = None) -> AccessibilityTreeSnapshot: ...
    def plan_isolated_session(self, *, display_id: str | None = None, width_px: int = 1920, height_px: int = 1080, tier: DesktopTier | str = DesktopTier.ISOLATED_HDESK) -> IsolatedSessionPlan: ...
    def capture_screen(self, output_path: str | Path, *, window_id: int | str | None = None, monitor: MonitorDpiGeometry | None = None, execute: bool = False) -> CaptureReceipt: ...
    def perform_action(self, action: str | InputActionKind, target: str = "", *, surface: str = "desktop", context: Mapping[str, Any] | None = None, x: int | None = None, y: int | None = None, text: str | None = None, keys: Sequence[str] = (), monitor: MonitorDpiGeometry | None = None, execute: bool = False, arm_foreground_copilot: bool | None = None) -> ActuationReceipt: ...
    def normalize_roi_milli(self, box: Sequence[int | float], monitor: MonitorDpiGeometry, *, space: str = "physical", box_format: str = "xywh") -> RoiNormMilli: ...
    def denormalize_roi_milli(self, roi: RoiNormMilli, monitor: MonitorDpiGeometry, *, space: str = "physical", box_format: str = "xywh") -> tuple[int, int, int, int]: ...
    def self_test(self) -> BackendSelfTestResult: ...


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def resolve_kill_switch_path(repo_root: str | Path | None = None, kill_switch_path: str | Path | None = None) -> Path:
    """Resolve the Ghost Hands kill-switch path, defaulting to ``<repo_root>/.ops/ghost_hands_kill_switch``."""
    return Path(kill_switch_path) if kill_switch_path is not None else Path(repo_root or ".") / _DEFAULT_KILL_SWITCH_REL


def check_kill_switch_fail_closed(kill_switch_path: Path, operation: str) -> None:
    """Fail closed via ``os.lstat`` if the kill switch (or dangling symlink) exists or fails stat."""
    try:
        os.lstat(kill_switch_path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise KillSwitchError(
            f"Kill switch check failed for {operation}: {exc}",
            details={"kill_switch_path": str(kill_switch_path), "operation": operation},
        ) from exc
    raise KillSwitchError(
        f"Ghost Hands kill switch is engaged; refusing {operation}",
        details={"kill_switch_path": str(kill_switch_path), "operation": operation},
    )


def validate_no_leading_dash(value: str, name: str) -> str:
    """Reject empty strings or option-like values starting with ``-``."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    if value.startswith("-"):
        raise ValueError(f"{name} must not start with '-': {value!r}")
    return value


def validate_capture_window_id(window_id: int | str | None) -> int | str | None:
    """Validate optional window identifier, rejecting bool, float, and leading-``-`` values."""
    if window_id is None:
        return None
    if isinstance(window_id, bool) or isinstance(window_id, float):
        raise ValueError(f"window_id must be a positive int or safe string, got {window_id!r}")
    if isinstance(window_id, int):
        if window_id <= 0:
            raise ValueError(f"window_id must be > 0, got {window_id!r}")
        return window_id
    if isinstance(window_id, str):
        stripped = window_id.strip()
        if not stripped or stripped.startswith("-") or any(ch.isspace() for ch in stripped):
            raise ValueError(f"window_id must be a non-empty safe identifier, got {window_id!r}")
        return stripped
    raise ValueError(f"window_id must be a positive int or safe string, got {window_id!r}")


def verify_capture_artifact(path: Path) -> tuple[bool, str]:
    """Verify an executed capture produced a non-empty regular file."""
    try:
        st = os.stat(path)
    except OSError as exc:
        return False, f"capture output missing or unreadable ({path.name}): {exc}"
    if not path.is_file():
        return False, f"capture output is not a regular file: {path.name}"
    if st.st_size <= 0:
        return False, f"capture output is empty (0 bytes): {path.name}"
    return True, ""


def enforce_action_policy(
    policy: TierPolicy,
    kill_switch_path: Path,
    action: str,
    target: str = "",
    *,
    surface: str = "desktop",
    context: Mapping[str, Any] | None = None,
    arm_foreground_copilot: bool | None = None,
) -> PolicyDecision:
    """Check the kill switch fail-closed, then enforce ``TierPolicy`` with Tier-B raising."""
    check_kill_switch_fail_closed(kill_switch_path, f"action:{action}")
    decision = policy.enforce(
        action, target, surface=surface, context=context,
        arm_foreground_copilot=arm_foreground_copilot, raise_on_tier_b=True,
    )
    if decision.tier == ActionTier.BLOCKED.value or not decision.allowed:
        raise PermissionDeniedError(decision.reason, details=decision.to_dict())
    return decision


def validate_capture_output(output_path: str | Path, *, repo_root: str | Path | None = None) -> Path:
    """Validate that a capture output path satisfies the Hard Privacy Rail."""
    return validate_private_capture_path(output_path, repo_root=repo_root)


def _coerce_returncode(raw_rc: Any) -> tuple[int, str]:
    if isinstance(raw_rc, bool) or not isinstance(raw_rc, int):
        return -1, "runner result missing explicit integer returncode"
    return raw_rc, ""


def invoke_runner_safe(
    argv: Sequence[str],
    *,
    runner_fn: RunnerFn | None = None,
    timeout: float = _DEFAULT_RUNNER_TIMEOUT,
    env: Mapping[str, str] | None = None,
) -> SubprocessResult:
    """Execute an argv sequence safely without a shell and normalize the result fail-closed."""
    if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence):
        raise ValueError("argv must be a non-empty sequence of strings")
    cmd = list(argv)
    if not cmd or any(not isinstance(item, str) or not item for item in cmd):
        raise ValueError("argv must contain only non-empty strings")
    if runner_fn is not None:
        raw = runner_fn(cmd)
        if isinstance(raw, SubprocessResult):
            rc, err_msg = _coerce_returncode(raw.returncode)
            stderr = raw.stderr if not err_msg else (f"{raw.stderr}; {err_msg}" if raw.stderr else err_msg)
            return SubprocessResult(rc, raw.stdout, stderr)
        if isinstance(raw, Mapping):
            rc, err_msg = _coerce_returncode(raw.get("returncode"))
            stderr_raw = str(raw.get("stderr", "") or "")
            stderr = stderr_raw if not err_msg else (f"{stderr_raw}; {err_msg}" if stderr_raw else err_msg)
            return SubprocessResult(rc, str(raw.get("stdout", "") or ""), stderr)
        rc, err_msg = _coerce_returncode(getattr(raw, "returncode", None))
        stderr_raw = str(getattr(raw, "stderr", "") or "")
        stderr = stderr_raw if not err_msg else (f"{stderr_raw}; {err_msg}" if stderr_raw else err_msg)
        return SubprocessResult(rc, str(getattr(raw, "stdout", "") or ""), stderr)
    sub_env = {str(k): str(v) for k, v in env.items()} if env is not None else None
    completed = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False, shell=False, env=sub_env)
    return SubprocessResult(completed.returncode, completed.stdout or "", completed.stderr or "")


def emit_backend_decision_event(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: str,
    after: str,
    receipt_id: str,
    organ_id: str = ORGAN_ID,
    effective: bool = False,
    provenance: str = "live_execution",
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build canonical DecisionContractV1/DecisionEffectV1 and record in the ledger."""
    eff_prov = provenance if provenance in ("live_execution", "dry_run", "synthetic_test") else "dry_run"
    is_effective = bool(effective and eff_prov == "live_execution")
    contract: dict[str, Any] = {
        "schema_version": "DecisionContractV1", "producer_id": organ_id,
        "identified_consumer": consumer_id, "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1", "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if is_effective else "INVOKED",
        "provenance": eff_prov, "crash_count": 0,
        "behavioral_delta": {"changed": is_effective, "before": str(before), "after": str(after), "receipt_id": str(receipt_id)},
    }
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    try:
        record_organ_activation(
            organ_id, phase=f"ghost_hands.backends:{action}", invoked=True, effective=is_effective,
            provenance=eff_prov, decision_contract=contract, decision_effect=effect,
            detail={"action": action, **(detail or {})}, ops_dir=eff_ops,
        )
    except Exception:
        pass
    return contract, effect


def _normalize_tier_value(tier: DesktopTier | str) -> str:
    if isinstance(tier, DesktopTier):
        return tier.value
    raw = str(tier).strip().lower()
    if raw in ("isolated_hdesk", "isolated", "hdesk", "tier1", "tier_1", "tier-1"):
        return DesktopTier.ISOLATED_HDESK.value
    if raw in ("watchable_os_desktop", "watchable_vd", "watchable", "tier2", "tier_2", "tier-2"):
        return DesktopTier.WATCHABLE_OS_DESKTOP.value
    if raw in ("foreground_copilot", "foreground", "copilot", "tier3", "tier_3", "tier-3"):
        return DesktopTier.FOREGROUND_COPILOT.value
    return raw


class WindowsNativePlatformBackend:
    """Windows Ghost Hands backend bridging DesktopMatrix, DXGI, and UIA."""

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        which_fn: WhichFn | None = None,
        runner_fn: RunnerFn | None = None,
        kill_switch_path: str | Path | None = None,
        repo_root: str | Path | None = None,
        policy: TierPolicy | None = None,
        ops_dir: str | Path | None = None,
        platform_override: str | None = None,
    ) -> None:
        self._env = dict(os.environ if env is None else env)
        self._which_fn: WhichFn = shutil.which if which_fn is None else which_fn
        self._runner_fn = runner_fn
        self._repo_root = Path(repo_root) if repo_root is not None else None
        self.kill_switch_path = resolve_kill_switch_path(repo_root, kill_switch_path)
        self._policy = policy if policy is not None else TierPolicy(kill_switch_path=self.kill_switch_path)
        self._ops_dir = ops_dir
        self._platform_override = platform_override

    @property
    def platform(self) -> str:
        return "windows"

    @property
    def backend_name(self) -> str:
        return "windows_dxgi_uia"

    def _effective_win32(self) -> bool:
        return detect_platform(self._platform_override) == "windows" if self._platform_override is not None else sys.platform == "win32"

    def _tool_map(self) -> dict[str, bool]:
        return {"ghost_hands_cli": bool(self._which_fn("ghost_hands_cli")), "daemon": bool(self._which_fn("daemon"))}

    def probe_capabilities(self) -> PlatformCapabilityReport:
        is_win = self._effective_win32()
        tools = self._tool_map()
        notes: list[str] = []
        meta: dict[str, Any] = {}
        uia_ok = t1_ok = t2_ok = False
        try:
            caps = detect_desktop_capabilities(platform_name="win32" if is_win else sys.platform, kill_switch_path=self.kill_switch_path)
            uia_ok, t1_ok, t2_ok = bool(caps.uia_available), bool(caps.tier1_isolated_hdesk), bool(caps.tier2_watchable_os_desktop)
            notes.extend(caps.notes)
            meta["desktop_capabilities"] = caps.to_dict()
        except Exception as exc:
            notes.append(f"desktop_matrix probe skipped: {exc}")
        has_bin = tools["ghost_hands_cli"] or tools["daemon"]
        if not has_bin and meta.get("desktop_capabilities", {}).get("ghost_hands_cli_path") and self._which_fn is shutil.which:
            tools["ghost_hands_cli"] = True
            has_bin = True
        if not has_bin:
            notes.append("ghost_hands_cli/daemon binaries not found on PATH")
        return PlatformCapabilityReport(
            platform=self.platform, backend_name=self.backend_name,
            session_type=self._env.get("SESSIONNAME", "win32_interactive" if is_win else "non_windows"),
            available=is_win and (has_bin and (uia_ok or t1_ok or t2_ok)),
            display_server="win32_dwm_dxgi" if is_win else "unavailable",
            accessibility_available=uia_ok, capture_available=is_win and has_bin and (uia_ok or t1_ok or t2_ok),
            actuation_available=is_win and has_bin and (uia_ok or t1_ok or t2_ok), isolated_session_available=t1_ok or t2_ok,
            tools=tools, notes=tuple(notes), metadata=meta,
        )

    def inspect_accessibility_tree(self, target: str | int | None = None, *, monitor: MonitorDpiGeometry | None = None) -> AccessibilityTreeSnapshot:
        check_kill_switch_fail_closed(self.kill_switch_path, "inspect_accessibility_tree")
        geom = monitor or MonitorDpiGeometry()
        return AccessibilityTreeSnapshot(
            platform=self.platform, backend_name=self.backend_name,
            root_name="win32_desktop" if target is None else str(target), nodes=(),
            raw_format="stub", captured_utc=utc_now_iso(),
            notes=("Windows UIA live tree traversal not wired in pure-Python backend; use ghost_hands_cli/daemon", f"monitor={geom.monitor_id} scale={geom.dpi_scale}"),
            metadata={"target": target, "dpi_scale": geom.dpi_scale},
        )

    def plan_isolated_session(
        self, *, display_id: str | None = None, width_px: int = 1920, height_px: int = 1080,
        tier: DesktopTier | str = DesktopTier.ISOLATED_HDESK,
    ) -> IsolatedSessionPlan:
        norm_tier = _normalize_tier_value(tier)
        is_win, tools = self._effective_win32(), self._tool_map()
        disp = display_id or "fractalpus_hdesk_0"
        if norm_tier == DesktopTier.WATCHABLE_OS_DESKTOP.value:
            strategy = "virtual_desktop_ivdm"
            cmd: tuple[str, ...] = ("ghost_hands_cli", "desktop", "create", "--tier", norm_tier, "--name", disp)
            notes = ("Tier-2 watchable OS desktop planned via IVirtualDesktopManager",)
        else:
            strategy = "hdesk_create_desktop_w"
            cmd = ("ghost_hands_cli", "desktop", "create", "--tier", norm_tier, "--name", disp, "--width", str(width_px), "--height", str(height_px))
            notes = ("Tier-1 isolated Win32 desktop planned via CreateDesktopW / daemon lease",)
        return IsolatedSessionPlan(
            platform=self.platform, backend_name=self.backend_name, tier=norm_tier,
            strategy=strategy, display_id=disp, command=cmd,
            env_overrides={"FRACTALPUS_DESKTOP_ID": disp},
            available=is_win and (tools["ghost_hands_cli"] or tools["daemon"]), notes=notes,
        )

    def capture_screen(
        self, output_path: str | Path, *, window_id: int | str | None = None,
        monitor: MonitorDpiGeometry | None = None, execute: bool = False,
    ) -> CaptureReceipt:
        check_kill_switch_fail_closed(self.kill_switch_path, "capture_screen")
        validated = validate_capture_output(output_path, repo_root=self._repo_root)
        safe_win_id = validate_capture_window_id(window_id)
        geom = monitor or MonitorDpiGeometry()
        cmd = ["ghost_hands_cli", "capture", "--output", str(validated)] + (["--window-id", str(safe_win_id)] if safe_win_id is not None else [])
        w_px, h_px = (None, None) if safe_win_id is not None else (geom.width_px, geom.height_px)
        if not execute:
            return CaptureReceipt(
                platform=self.platform, backend_name=self.backend_name, ok=False,
                output_path=str(validated), command=tuple(cmd), strategy="dxgi_desktop_duplication",
                window_id=safe_win_id, dry_run=True, width_px=w_px, height_px=h_px,
                backing_scale=geom.dpi_scale, notes=("dry-run capture plan validated by Hard Privacy Rail",),
                error="NOT_IMPLEMENTED_ON_OS",
            )
        result = invoke_runner_safe(cmd, runner_fn=self._runner_fn, env=self._env)
        ok = result.returncode == 0
        notes: list[str] = [result.stderr.strip()] if result.stderr.strip() else []
        if ok:
            art_ok, art_note = verify_capture_artifact(validated)
            if not art_ok:
                ok = False
                notes.append(art_note)
        return CaptureReceipt(
            platform=self.platform, backend_name=self.backend_name, ok=ok,
            output_path=str(validated), command=tuple(cmd), strategy="dxgi_desktop_duplication",
            window_id=safe_win_id, dry_run=False, width_px=w_px, height_px=h_px,
            backing_scale=geom.dpi_scale, notes=tuple(notes),
            metadata={"returncode": result.returncode, "stdout": result.stdout},
        )

    def perform_action(
        self, action: str | InputActionKind, target: str = "", *, surface: str = "desktop",
        context: Mapping[str, Any] | None = None, x: int | None = None, y: int | None = None,
        text: str | None = None, keys: Sequence[str] = (), monitor: MonitorDpiGeometry | None = None,
        execute: bool = False, arm_foreground_copilot: bool | None = None,
    ) -> ActuationReceipt:
        action_str = action.value if isinstance(action, InputActionKind) else str(action)
        decision = enforce_action_policy(
            self._policy, self.kill_switch_path, action_str, target,
            surface=surface, context=context, arm_foreground_copilot=arm_foreground_copilot,
        )
        if decision.rule_id == "TIER_A_DESKTOP_PROBE":
            if text is not None or keys:
                raise ValueError(f"Read-only probe action {action_str!r} rejects text/keys payloads")
            return ActuationReceipt(
                platform=self.platform, backend_name=self.backend_name, ok=False,
                action=action_str, target=target, tier=decision.tier, allowed=decision.allowed,
                dispatched=False, dry_run=not execute, command=(),
                policy_rule_id=decision.rule_id,
                reason="read-only probe action cannot execute via perform_action; use capture_screen() or inspect_accessibility_tree()",
                metadata={"read_only_probe": True},
            )
        cmd = ["ghost_hands_cli", "input", action_str]
        if target:
            cmd.extend(["--target", target])
        if x is not None and y is not None:
            cmd.extend(["--x", str(x), "--y", str(y)])
        if text is not None:
            cmd.extend(["--text", text])
        if keys:
            cmd.extend(["--keys", ",".join(keys)])
        if not execute:
            return ActuationReceipt(
                platform=self.platform, backend_name=self.backend_name, ok=False,
                action=action_str, target=target, tier=decision.tier, allowed=decision.allowed,
                dispatched=False, dry_run=True, command=tuple(cmd),
                policy_rule_id=decision.rule_id, reason=decision.reason,
                metadata={"dpi_scale": monitor.dpi_scale if monitor else 1.0},
                error="NOT_IMPLEMENTED_ON_OS",
            )
        result = invoke_runner_safe(cmd, runner_fn=self._runner_fn, env=self._env)
        return ActuationReceipt(
            platform=self.platform, backend_name=self.backend_name, ok=result.returncode == 0,
            action=action_str, target=target, tier=decision.tier, allowed=decision.allowed,
            dispatched=result.returncode == 0, dry_run=False, command=tuple(cmd),
            policy_rule_id=decision.rule_id, reason=decision.reason if result.returncode == 0 else (result.stderr.strip() or f"rc={result.returncode}"),
            metadata={"returncode": result.returncode, "stderr": result.stderr},
        )

    def normalize_roi_milli(self, box: Sequence[int | float], monitor: MonitorDpiGeometry, *, space: str = "physical", box_format: str = "xywh") -> RoiNormMilli:
        return px_box_to_roi_norm_milli(box, monitor, space=space, box_format=box_format)

    def denormalize_roi_milli(self, roi: RoiNormMilli, monitor: MonitorDpiGeometry, *, space: str = "physical", box_format: str = "xywh") -> tuple[int, int, int, int]:
        return roi_norm_milli_to_px_box(roi, monitor, space=space, box_format=box_format)

    def self_test(self) -> BackendSelfTestResult:
        check_kill_switch_fail_closed(self.kill_switch_path, "windows.self_test")
        checks: dict[str, bool] = {}
        errors: list[str] = []
        cap_report: PlatformCapabilityReport | None = None
        session_plan: IsolatedSessionPlan | None = None
        try:
            cap_report = self.probe_capabilities()
            checks["probe_capabilities"] = isinstance(cap_report, PlatformCapabilityReport)
        except Exception as exc:
            checks["probe_capabilities"] = False
            errors.append(f"probe_capabilities: {exc}")
        try:
            session_plan = self.plan_isolated_session()
            checks["plan_isolated_session"] = bool(session_plan.command)
        except Exception as exc:
            checks["plan_isolated_session"] = False
            errors.append(f"plan_isolated_session: {exc}")
        try:
            mon = MonitorDpiGeometry(width_px=1920, height_px=1080, dpi_scale=1.5)
            box = self.denormalize_roi_milli(self.normalize_roi_milli((192, 108, 384, 216), mon), mon)
            checks["roi_roundtrip"] = abs(box[0] - 192) <= 2 and abs(box[1] - 108) <= 2
        except Exception as exc:
            checks["roi_roundtrip"] = False
            errors.append(f"roi_roundtrip: {exc}")
        ok = all(checks.values()) and not errors
        live_avail = bool(cap_report is not None and cap_report.available)
        contract, effect = emit_backend_decision_event(
            action="windows.self_test", consumer_id="ghost_hands.backends.self_test_consumer",
            activation_mechanism="WindowsNativePlatformBackend.self_test",
            before="untested", after=f"ok:{ok},available:{live_avail}",
            receipt_id=f"selftest:{self.platform}:{self.backend_name}:{ok}",
            effective=(ok and live_avail),
            provenance="live_execution" if live_avail else "dry_run",
            ops_dir=self._ops_dir, detail={"checks": checks, "errors": errors, "available": live_avail},
        )
        return BackendSelfTestResult(
            platform=self.platform, backend_name=self.backend_name, ok=ok, checks=checks,
            errors=tuple(errors), capability_report=cap_report, isolated_session_plan=session_plan,
            decision_contract=contract, decision_effect=effect,
        )


def detect_platform(platform_override: str | None = None) -> str:
    """Normalize a platform identifier to one of ``SUPPORTED_PLATFORMS``."""
    raw = sys.platform if platform_override is None else platform_override
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"Unsupported platform identifier: {raw!r}")
    normalized = _PLATFORM_ALIASES.get(raw.strip().lower())
    if normalized is None:
        raise ValueError(f"Unsupported platform {raw!r}; expected one of {SUPPORTED_PLATFORMS}")
    return normalized


def get_platform_backend(
    platform_override: str | None = None, *, env: Mapping[str, str] | None = None,
    which_fn: WhichFn | None = None, runner_fn: RunnerFn | None = None,
    kill_switch_path: str | Path | None = None, repo_root: str | Path | None = None,
    policy: TierPolicy | None = None, ops_dir: str | Path | None = None,
) -> GhostHandsPlatformBackend:
    """Instantiate the Ghost Hands platform backend for the target OS."""
    target = detect_platform(platform_override)
    kwargs: dict[str, Any] = {
        "env": env, "which_fn": which_fn, "runner_fn": runner_fn,
        "kill_switch_path": kill_switch_path, "repo_root": repo_root,
        "policy": policy, "ops_dir": ops_dir,
    }
    if target == "windows":
        backend: GhostHandsPlatformBackend = WindowsNativePlatformBackend(**kwargs, platform_override=platform_override)
    elif target == "linux":
        backend = LinuxAtSpiWaylandBackend(**kwargs)
    else:
        backend = MacOsAxScreenCaptureBackend(**kwargs)
    emit_backend_decision_event(
        action="get_platform_backend", consumer_id="ghost_hands.backends.router_consumer",
        activation_mechanism="fractalpus.ghost_hands.backends.get_platform_backend",
        before=f"platform_override:{platform_override}",
        after=f"backend:{backend.platform}:{backend.backend_name}",
        receipt_id=f"route:{backend.platform}:{backend.backend_name}",
        effective=False, provenance="dry_run", ops_dir=ops_dir,
    )
    return backend


def probe_all_backends(**kwargs: Any) -> dict[str, PlatformCapabilityReport]:
    """Probe capabilities across all supported platform backends."""
    reports = {plat: get_platform_backend(plat, **kwargs).probe_capabilities() for plat in SUPPORTED_PLATFORMS}
    any_avail = any(r.available for r in reports.values())
    emit_backend_decision_event(
        action="probe_all_backends", consumer_id="ghost_hands.backends.probe_consumer",
        activation_mechanism="fractalpus.ghost_hands.backends.probe_all_backends",
        before="unprobed", after=f"probed:{','.join(sorted(reports))},any_available:{any_avail}",
        receipt_id=f"probe_all:{len(reports)}", effective=False,
        provenance="live_execution" if any_avail else "dry_run", ops_dir=kwargs.get("ops_dir"),
    )
    return reports


def self_test_all_backends(**kwargs: Any) -> dict[str, BackendSelfTestResult]:
    """Run non-destructive self-tests across all supported platform backends."""
    results = {plat: get_platform_backend(plat, **kwargs).self_test() for plat in SUPPORTED_PLATFORMS}
    all_ok = all(item.ok for item in results.values())
    all_avail = all(item.capability_report is not None and item.capability_report.available for item in results.values())
    emit_backend_decision_event(
        action="self_test_all_backends", consumer_id="ghost_hands.backends.self_test_consumer",
        activation_mechanism="fractalpus.ghost_hands.backends.self_test_all_backends",
        before="untested", after=f"all_ok:{all_ok},all_available:{all_avail}",
        receipt_id=f"self_test_all:{all_ok}", effective=(all_ok and all_avail),
        provenance="live_execution" if (all_ok and all_avail) else "dry_run", ops_dir=kwargs.get("ops_dir"),
    )
    return results


# Sibling platform backends imported after all shared contracts/helpers are bound.
from fractalpus.ghost_hands.backends.linux_atspi_wayland import LinuxAtSpiWaylandBackend  # noqa: E402
from fractalpus.ghost_hands.backends.macos_ax_screencapture import MacOsAxScreenCaptureBackend  # noqa: E402

__all__ = [
    "ORGAN_ID", "SUPPORTED_PLATFORMS", "RunnerFn", "WhichFn",
    "ActionTier", "AuthGateError", "GhostHandsError", "DesktopTier", "InputActionKind",
    "KillSwitchError", "MonitorDpiGeometry", "PermissionDeniedError", "PolicyDecision",
    "PrivatePathViolationError", "RoiNormMilli", "TierPolicy",
    "SubprocessResult", "PlatformCapabilityReport", "AccessibilityNode",
    "AccessibilityTreeSnapshot", "IsolatedSessionPlan", "CaptureReceipt",
    "ActuationReceipt", "BackendSelfTestResult", "GhostHandsPlatformBackend",
    "utc_now_iso", "resolve_kill_switch_path", "check_kill_switch_fail_closed",
    "validate_no_leading_dash", "validate_capture_window_id", "verify_capture_artifact",
    "enforce_action_policy", "validate_capture_output", "invoke_runner_safe",
    "emit_backend_decision_event", "WindowsNativePlatformBackend",
    "LinuxAtSpiWaylandBackend", "MacOsAxScreenCaptureBackend",
    "detect_platform", "get_platform_backend", "probe_all_backends", "self_test_all_backends",
]
