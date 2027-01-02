"""Parallel private Chrome CC0 asset discovery & staging readiness workflow.

Expresses browser navigation, tab-group isolation, download button clicks,
and verification strictly via genuine OS hardware-level UI actions. Fails
closed on banned bypass actions (``urllib``, ``curl``, ``wget``,
``Runtime.evaluate``, etc.) and surfaces Tier B human-confirmation pauses
for login/MFA, CAPTCHA/bot challenges, and payment/checkout walls.

Concurrency is governed strictly by host backpressure (RAM/CPU/latency/429)
with zero invented concurrency caps.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.ghost_hands.parallel_chrome_canon_verifier import (
    ParallelChromeCanonReceipt,
    verify_parallel_chrome_install_steps,
)

__all__ = [
    "BANNED_BYPASS_TOKENS",
    "HARDWARE_UI_ACTION_KINDS",
    "HONESTY_LADDER_STATES",
    "TIER_B_PAUSE_TRIGGERS",
    "CC0AssetSpec",
    "CC0StagingReceipt",
    "ChromeTabGroupLane",
    "HardwareActionStep",
    "ParallelCC0InstallPlan",
    "build_parallel_chrome_cc0_plan",
    "detect_banned_bypass",
    "detect_tier_b_triggers",
    "evaluate_cc0_lane_readiness",
    "validate_hardware_only_steps",
    "validate_staging_path",
    "verify_plan_canon_law1",
]

HONESTY_LADDER_STATES: tuple[str, ...] = (
    "live_verified",
    "degraded",
    "unavailable",
    "unverified",
    "paused_tier_b",
)

HARDWARE_UI_ACTION_KINDS: frozenset[str] = frozenset(
    {
        "hardware_mouse_move",
        "hardware_click",
        "hardware_drag",
        "hardware_scroll",
        "hardware_keypress",
        "hardware_hotkey",
        "ui_read_only_inspect",
        "pixel_verify",
    }
)

BANNED_BYPASS_TOKENS: tuple[str, ...] = (
    "urllib",
    "curl",
    "requests.",
    "wget",
    "http.client",
    "httpx",
    "aiohttp",
    "runtime.evaluate",
    "cdp.evaluate",
    "wm_settext",
    "bpy.",
    "dcc_3d --background",
    "fluidsynth",
    "daw_audio -renderproject",
)

TIER_B_PAUSE_TRIGGERS: frozenset[str] = frozenset(
    {
        "login_or_mfa",
        "captcha_or_bot_challenge",
        "payment_or_checkout_wall",
        "external_post_or_message",
        "destructive_mutation",
    }
)

_TIER_B_KEYWORD_MAP: tuple[tuple[str, str], ...] = (
    ("captcha", "captcha_or_bot_challenge"),
    ("turnstile", "captcha_or_bot_challenge"),
    ("recaptcha", "captcha_or_bot_challenge"),
    ("hcaptcha", "captcha_or_bot_challenge"),
    ("verify you are human", "captcha_or_bot_challenge"),
    ("bot challenge", "captcha_or_bot_challenge"),
    ("login", "login_or_mfa"),
    ("sign in", "login_or_mfa"),
    ("mfa", "login_or_mfa"),
    ("two-factor", "login_or_mfa"),
    ("2fa", "login_or_mfa"),
    ("checkout", "payment_or_checkout_wall"),
    ("payment", "payment_or_checkout_wall"),
    ("credit card", "payment_or_checkout_wall"),
    ("billing", "payment_or_checkout_wall"),
    ("destructive", "destructive_mutation"),
    ("external post", "external_post_or_message"),
)

_FORBIDDEN_PATH_SEGMENTS: frozenset[str] = frozenset(
    {
        ".env",
        "credentials",
        "secrets",
        "id_rsa",
        "id_ed25519",
    }
)


@dataclass(frozen=True)
class CC0AssetSpec:
    """Declarative specification for a CC0 asset discovered via private Chrome."""

    asset_id: str
    title: str
    source_url: str
    license_label: str = "CC0"
    expected_filename: str = ""
    tab_group_name: str = ""
    expected_sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "title": self.title,
            "source_url": self.source_url,
            "license_label": self.license_label,
            "expected_filename": self.expected_filename,
            "tab_group_name": self.tab_group_name,
            "expected_sha256": self.expected_sha256,
        }


@dataclass(frozen=True)
class HardwareActionStep:
    """Single OS hardware-level UI step (or read-only inspection step)."""

    step_id: str
    action_kind: str
    target_description: str
    tab_group_name: str
    command_or_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "action_kind": self.action_kind,
            "target_description": self.target_description,
            "tab_group_name": self.tab_group_name,
            "command_or_note": self.command_or_note,
        }


@dataclass(frozen=True)
class ChromeTabGroupLane:
    """Isolated private Chrome tab-group lane for one or more CC0 assets."""

    lane_id: str
    tab_group_name: str
    profile_label: str
    staging_dir: str
    asset_specs: tuple[CC0AssetSpec, ...]
    steps: tuple[HardwareActionStep, ...]
    tier_b_pauses: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane_id": self.lane_id,
            "tab_group_name": self.tab_group_name,
            "profile_label": self.profile_label,
            "staging_dir": self.staging_dir,
            "asset_specs": [a.to_dict() for a in self.asset_specs],
            "steps": [s.to_dict() for s in self.steps],
            "tier_b_pauses": list(self.tier_b_pauses),
        }


@dataclass(frozen=True)
class ParallelCC0InstallPlan:
    """Full parallel private Chrome CC0 staging plan with fail-closed validation."""

    plan_id: str
    staging_root: str
    lanes: tuple[ChromeTabGroupLane, ...]
    concurrency_policy: str
    hardware_only_verified: bool
    violations: tuple[str, ...]
    tier_b_pause_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "staging_root": self.staging_root,
            "lane_count": len(self.lanes),
            "lanes": [lane.to_dict() for lane in self.lanes],
            "concurrency_policy": self.concurrency_policy,
            "hardware_only_verified": self.hardware_only_verified,
            "violations": list(self.violations),
            "tier_b_pause_reasons": list(self.tier_b_pause_reasons),
        }


@dataclass(frozen=True)
class CC0StagingReceipt:
    """Honesty-Ladder staging receipt for a single CC0 asset lane."""

    lane_id: str
    asset_id: str
    state: str
    live_verified: bool
    staging_path: str | None
    reasons: tuple[str, ...]
    tier_b_pause: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane_id": self.lane_id,
            "asset_id": self.asset_id,
            "state": self.state,
            "live_verified": self.live_verified,
            "staging_path": self.staging_path,
            "reasons": list(self.reasons),
            "tier_b_pause": self.tier_b_pause,
        }


def validate_staging_path(path_str: str) -> tuple[bool, tuple[str, ...]]:
    """Validate that a staging path is isolated, non-traversing, and secret-free."""
    if not isinstance(path_str, str) or not path_str.strip():
        return (False, ("empty_staging_path",))
    if "\x00" in path_str:
        return (False, ("null_byte_in_staging_path",))

    normalized = path_str.strip().replace("\\", "/")
    parts = [p for p in normalized.split("/") if p]
    reasons: list[str] = []

    if ".." in parts:
        reasons.append("path_traversal_detected")
    for part in parts:
        low = part.lower()
        if low in _FORBIDDEN_PATH_SEGMENTS or low.endswith((".pem", ".key")):
            reasons.append(f"forbidden_path_segment:{low}")

    return (not reasons, tuple(reasons))


def detect_banned_bypass(text: str) -> tuple[str, ...]:
    """Return any banned bypass tokens detected in ``text``."""
    if not isinstance(text, str) or not text:
        return ()
    low = text.lower()
    hits = [token for token in BANNED_BYPASS_TOKENS if token in low]
    return tuple(dict.fromkeys(hits))


def validate_hardware_only_steps(
    steps: Sequence[HardwareActionStep],
) -> tuple[bool, tuple[str, ...]]:
    """Fail-closed guard enforcing genuine OS hardware-level UI steps only."""
    violations: list[str] = []
    for step in steps:
        if not isinstance(step, HardwareActionStep):
            violations.append(f"invalid_step_type:{type(step).__name__}")
            continue
        if step.action_kind not in HARDWARE_UI_ACTION_KINDS:
            violations.append(f"disallowed_action_kind:{step.step_id}:{step.action_kind}")
        combined = f"{step.target_description} {step.command_or_note}"
        for token in detect_banned_bypass(combined):
            violations.append(f"banned_bypass:{step.step_id}:{token}")
    return (not violations, tuple(violations))


def detect_tier_b_triggers(
    signals: Sequence[str] | Mapping[str, Any],
) -> tuple[str, ...]:
    """Detect Tier B human-confirmation pause triggers from UI/page signals."""
    raw_items: list[str] = []
    if isinstance(signals, Mapping):
        for key, val in signals.items():
            if val:
                raw_items.append(str(key))
                if isinstance(val, str):
                    raw_items.append(val)
    elif isinstance(signals, Sequence) and not isinstance(signals, (str, bytes, bytearray)):
        raw_items.extend(str(item) for item in signals if item)

    found: list[str] = []
    for item in raw_items:
        low = item.strip().lower()
        if low in TIER_B_PAUSE_TRIGGERS:
            found.append(low)
            continue
        for keyword, trigger in _TIER_B_KEYWORD_MAP:
            if keyword in low:
                found.append(trigger)
    return tuple(dict.fromkeys(found))


def _build_lane_steps(
    lane_id: str,
    tab_group_name: str,
    assets: Sequence[CC0AssetSpec],
) -> tuple[HardwareActionStep, ...]:
    """Build genuine OS hardware-level UI steps for one private Chrome tab group."""
    steps: list[HardwareActionStep] = [
        HardwareActionStep(
            step_id=f"{lane_id}-open-group",
            action_kind="hardware_hotkey",
            target_description=f"Open private Chrome window and isolate tab group '{tab_group_name}'",
            tab_group_name=tab_group_name,
        ),
    ]
    for idx, asset in enumerate(assets, start=1):
        prefix = f"{lane_id}-a{idx}"
        steps.extend(
            [
                HardwareActionStep(
                    step_id=f"{prefix}-focus-bar",
                    action_kind="hardware_hotkey",
                    target_description="Focus browser address bar",
                    tab_group_name=tab_group_name,
                ),
                HardwareActionStep(
                    step_id=f"{prefix}-navigate",
                    action_kind="hardware_keypress",
                    target_description=f"Type asset source URL and press Enter for '{asset.asset_id}'",
                    tab_group_name=tab_group_name,
                    command_or_note=asset.source_url,
                ),
                HardwareActionStep(
                    step_id=f"{prefix}-inspect-license",
                    action_kind="ui_read_only_inspect",
                    target_description=f"Confirm '{asset.license_label}' license badge is visible",
                    tab_group_name=tab_group_name,
                ),
                HardwareActionStep(
                    step_id=f"{prefix}-click-download",
                    action_kind="hardware_click",
                    target_description=f"Click Download button for '{asset.title}'",
                    tab_group_name=tab_group_name,
                ),
                HardwareActionStep(
                    step_id=f"{prefix}-verify-pixel",
                    action_kind="pixel_verify",
                    target_description=f"Verify download completion indicator for '{asset.asset_id}'",
                    tab_group_name=tab_group_name,
                ),
            ]
        )
    return tuple(steps)


def build_parallel_chrome_cc0_plan(
    assets: Sequence[CC0AssetSpec],
    *,
    staging_root: str = ".ops/staging/cc0",
    profile_prefix: str = "cc0-private-lane",
    plan_id: str = "za3-cc0-plan",
    tier_b_signals: Mapping[str, Sequence[str]] | None = None,
) -> ParallelCC0InstallPlan:
    """Build a parallel private Chrome CC0 asset staging plan.

    Zero invented concurrency caps: every distinct tab group spawns its own
    isolated lane, to be scheduled dynamically under host RAM/CPU backpressure.
    """
    violations: list[str] = []
    root_ok, root_reasons = validate_staging_path(staging_root)
    if not root_ok:
        violations.extend(root_reasons)

    grouped: dict[str, list[CC0AssetSpec]] = {}
    for idx, asset in enumerate(assets, start=1):
        group_name = asset.tab_group_name.strip() or f"cc0-group-{idx}"
        grouped.setdefault(group_name, []).append(asset)

    lanes: list[ChromeTabGroupLane] = []
    all_tier_b: list[str] = []
    clean_root = staging_root.strip().rstrip("/\\")

    for lane_idx, (group_name, group_assets) in enumerate(grouped.items(), start=1):
        lane_id = f"lane-{lane_idx}"
        profile_label = f"{profile_prefix}-{lane_idx}"
        staging_dir = f"{clean_root}/{lane_id}"
        dir_ok, dir_reasons = validate_staging_path(staging_dir)
        if not dir_ok:
            violations.extend(f"{lane_id}:{r}" for r in dir_reasons)

        steps = _build_lane_steps(lane_id, group_name, group_assets)
        steps_ok, step_violations = validate_hardware_only_steps(steps)
        if not steps_ok:
            violations.extend(step_violations)

        lane_signals: list[str] = []
        if tier_b_signals:
            lane_signals.extend(tier_b_signals.get(group_name, ()))
            lane_signals.extend(tier_b_signals.get(lane_id, ()))
        pauses = detect_tier_b_triggers(lane_signals)
        all_tier_b.extend(pauses)

        lanes.append(
            ChromeTabGroupLane(
                lane_id=lane_id,
                tab_group_name=group_name,
                profile_label=profile_label,
                staging_dir=staging_dir,
                asset_specs=tuple(group_assets),
                steps=steps,
                tier_b_pauses=pauses,
            )
        )

    deduped_violations = tuple(dict.fromkeys(violations))
    deduped_pauses = tuple(dict.fromkeys(all_tier_b))
    return ParallelCC0InstallPlan(
        plan_id=plan_id,
        staging_root=clean_root,
        lanes=tuple(lanes),
        concurrency_policy="backpressure_only",
        hardware_only_verified=not deduped_violations,
        violations=deduped_violations,
        tier_b_pause_reasons=deduped_pauses,
    )


def evaluate_cc0_lane_readiness(
    plan: ParallelCC0InstallPlan,
    *,
    browser_available: bool = True,
    hardware_input_ready: bool = True,
) -> dict[str, Any]:
    """Evaluate Honesty-Ladder readiness for a ``ParallelCC0InstallPlan``."""
    receipts: list[CC0StagingReceipt] = []
    for lane in plan.lanes:
        for asset in lane.asset_specs:
            if not plan.hardware_only_verified:
                state = "unavailable"
                reasons = plan.violations
                pause = None
            elif lane.tier_b_pauses:
                state = "paused_tier_b"
                reasons = lane.tier_b_pauses
                pause = lane.tier_b_pauses[0]
            elif not browser_available or not hardware_input_ready:
                state = "degraded"
                reasons_list: list[str] = []
                if not browser_available:
                    reasons_list.append("browser_unavailable")
                if not hardware_input_ready:
                    reasons_list.append("hardware_input_not_ready")
                reasons = tuple(reasons_list)
                pause = None
            else:
                state = "unverified"
                reasons = ("plan_ready_pending_live_hardware_run",)
                pause = None

            receipts.append(
                CC0StagingReceipt(
                    lane_id=lane.lane_id,
                    asset_id=asset.asset_id,
                    state=state,
                    live_verified=(state == "live_verified"),
                    staging_path=f"{lane.staging_dir}/{asset.expected_filename or asset.asset_id}",
                    reasons=reasons,
                    tier_b_pause=pause,
                )
            )

    if not plan.hardware_only_verified:
        overall_state = "unavailable"
    elif plan.tier_b_pause_reasons:
        overall_state = "paused_tier_b"
    elif not browser_available or not hardware_input_ready:
        overall_state = "degraded"
    else:
        overall_state = "unverified"

    return {
        "plan_id": plan.plan_id,
        "overall_state": overall_state,
        "live_verified": False,
        "lane_count": len(plan.lanes),
        "concurrency_policy": plan.concurrency_policy,
        "hardware_only_verified": plan.hardware_only_verified,
        "violations": list(plan.violations),
        "tier_b_pause_reasons": list(plan.tier_b_pause_reasons),
        "receipts": [r.to_dict() for r in receipts],
    }


def verify_plan_canon_law1(
    plan: ParallelCC0InstallPlan,
    *,
    require_non_empty: bool = False,
    expected_sha384: str | None = None,
) -> ParallelChromeCanonReceipt:
    """Verify all planned steps across ``plan.lanes`` against Canon Law 1."""
    all_steps: list[HardwareActionStep] = [step for lane in plan.lanes for step in lane.steps]
    return verify_parallel_chrome_install_steps(
        all_steps,
        require_non_empty=require_non_empty,
        expected_sha384=expected_sha384,
    )
