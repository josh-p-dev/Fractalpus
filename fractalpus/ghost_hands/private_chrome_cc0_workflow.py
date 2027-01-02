"""Parallel private Chrome CC0 asset browsing & staging workflow pack.

Enforces Canon Law 1 (hardware-only OS browser UI actions), isolated private
browser profiles (zero personal Chrome/Edge/Brave profile access, zero remote
debugging ports), strict CC0/public-domain license gating, Tier-B pause walls
(login/MFA, CAPTCHA/Turnstile, KYC, payment/checkout), and headroom-driven
parallelism with zero invented concurrency caps.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.browser_farm import (
    ALLOWED_HARDWARE_ACTIONS,
    FORBIDDEN_HOLLOWING_ACTIONS,
    FORBIDDEN_PAYLOAD_MARKERS,
    BrowserFarm,
    BrowserFarmError,
    CanonLawViolationError,
    HardwareActionReceipt,
    TabGroupSpec,
    probe_browser_headroom,
)
from fractalpus.ghost_hands.private_chrome_canon_verifier import (
    PrivateChromeAction,
    verify_private_chrome_canon_compliance,
    verify_private_chrome_launch_args,
    verify_private_chrome_step,
)
from fractalpus.ghost_hands.readiness_probe import probe_cpu_load

# Extra hollowing action tokens rejected strictly by this CC0 workflow pack
# in addition to FORBIDDEN_HOLLOWING_ACTIONS from browser_farm.
_EXTRA_FORBIDDEN_ACTION_TOKENS: tuple[str, ...] = (
    "urllib",
    "curl",
    "requests",
    "http_download",
    "runtime.evaluate",
    "cdp_js_inject",
    "cdp_evaluate",
    "js_inject",
    "dom_mutate",
    "wm_settext",
    "cli_bypass",
)

# Positive CC0 / Public Domain license markers (case-insensitive).
_CC0_POSITIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bcc0(?:\s*[-_.]?\s*1\.0)?\b", re.IGNORECASE),
    re.compile(r"\bcreative\s+commons\s+zero\b", re.IGNORECASE),
    re.compile(r"\bpublic\s+domain(?:\s+dedication|\s+mark)?\b", re.IGNORECASE),
    re.compile(r"\bpd0\b", re.IGNORECASE),
    re.compile(r"\bpdm\b", re.IGNORECASE),
    re.compile(r"creativecommons\.org/publicdomain/zero", re.IGNORECASE),
)

# Non-CC0 / restrictive / ambiguous license markers that must fail closed.
_NON_CC0_REJECT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bcc\s*[-_ ]?\s*by\b", re.IGNORECASE),
    re.compile(r"\bcc\s*[-_ ]?\s*nc\b", re.IGNORECASE),
    re.compile(r"\bcc\s*[-_ ]?\s*nd\b", re.IGNORECASE),
    re.compile(r"\bcc\s*[-_ ]?\s*sa\b", re.IGNORECASE),
    re.compile(r"\ball\s+rights\s+reserved\b", re.IGNORECASE),
    re.compile(r"\bproprietary\b", re.IGNORECASE),
    re.compile(r"\bcommercial\s+license\b", re.IGNORECASE),
    re.compile(r"\bgpl\b", re.IGNORECASE),
    re.compile(r"\blgpl\b", re.IGNORECASE),
    re.compile(r"\bagpl\b", re.IGNORECASE),
    re.compile(r"\bmit\s+license\b", re.IGNORECASE),
    re.compile(r"\bapache\s+2", re.IGNORECASE),
    re.compile(r"\bunknown\b", re.IGNORECASE),
    re.compile(r"\bunspecified\b", re.IGNORECASE),
)

# Structured Tier-B pause wall detectors (zero auto-bypass).
_TIER_B_WALL_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "captcha_turnstile",
        (
            "captcha",
            "recaptcha",
            "hcaptcha",
            "turnstile",
            "verify you are human",
            "anti-bot",
            "are you a robot",
        ),
    ),
    (
        "login_mfa",
        (
            "login",
            "sign in",
            "signin",
            "mfa",
            "2fa",
            "two-factor",
            "one-time code",
            "otp",
            "passkey",
            "auth wall",
        ),
    ),
    (
        "kyc",
        (
            "kyc",
            "identity verification",
            "verify your identity",
            "government id",
            "passport required",
        ),
    ),
    (
        "payment_checkout",
        (
            "payment",
            "checkout",
            "credit card",
            "billing",
            "paywall",
            "purchase required",
            "subscribe to download",
        ),
    ),
)

HardwareDriver = Callable[[str, str, dict[str, Any]], dict[str, Any]]
CpuLoadProbe = Callable[[], tuple[float, str]]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class CC0HardwareStep:
    """Single hardware-only browser UI step within a CC0 workflow."""

    stage: str
    action_type: str
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "action_type": self.action_type,
            "payload": dict(self.payload),
        }


@dataclass(frozen=True)
class CC0AssetSpec:
    """Specification for browsing, verifying, and staging a single CC0 asset."""

    asset_id: str
    title: str
    source_url: str
    search_query: str = ""
    license_label: str = ""
    license_url: str = ""
    download_target_name: str = ""
    page_signals: tuple[str, ...] = ()
    extra_steps: tuple[CC0HardwareStep, ...] = ()
    extra_launch_args: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "title": self.title,
            "source_url": self.source_url,
            "search_query": self.search_query,
            "license_label": self.license_label,
            "license_url": self.license_url,
            "download_target_name": self.download_target_name,
            "page_signals": list(self.page_signals),
            "extra_steps": [s.to_dict() for s in self.extra_steps],
            "extra_launch_args": list(self.extra_launch_args),
        }


@dataclass(frozen=True)
class CC0WorkflowResult:
    """Honest structured receipt for a single private Chrome CC0 workflow run."""

    ok: bool
    asset_id: str
    status: str  # "staged" | "rejected_license" | "tier_b_paused" | "blocked_canon_law" | "error"
    lease_id: str | None
    staged: bool
    paused: bool
    tier_b_pause_reason: str | None
    license_verified: bool
    license_reason: str
    hardware_receipts: tuple[dict[str, Any], ...]
    canon_law_violations: tuple[str, ...]
    timestamp_utc: str
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "asset_id": self.asset_id,
            "status": self.status,
            "lease_id": self.lease_id,
            "staged": self.staged,
            "paused": self.paused,
            "tier_b_pause_reason": self.tier_b_pause_reason,
            "license_verified": self.license_verified,
            "license_reason": self.license_reason,
            "hardware_receipts": list(self.hardware_receipts),
            "canon_law_violations": list(self.canon_law_violations),
            "timestamp_utc": self.timestamp_utc,
            "error": self.error,
        }


def validate_cc0_hardware_step(
    action_type: str,
    payload: Mapping[str, Any] | None = None,
) -> None:
    """Fail-closed Canon Law 1 validator for CC0 workflow actions and payloads."""
    normalized = str(action_type).strip()
    low_action = normalized.lower()

    if low_action in FORBIDDEN_HOLLOWING_ACTIONS:
        raise CanonLawViolationError(f"Forbidden hollowing action rejected: {normalized}")

    for token in _EXTRA_FORBIDDEN_ACTION_TOKENS:
        if token in low_action:
            raise CanonLawViolationError(
                f"Forbidden hollowing action token '{token}' rejected: {normalized}"
            )

    if normalized not in ALLOWED_HARDWARE_ACTIONS:
        raise CanonLawViolationError(
            f"Disallowed non-hardware action_type rejected: {normalized}"
        )

    if payload:
        flat = str(dict(payload)).lower()
        for marker in FORBIDDEN_PAYLOAD_MARKERS:
            if marker in flat:
                raise CanonLawViolationError(
                    f"Forbidden bypass marker '{marker}' detected in CC0 payload"
                )
        for token in _EXTRA_FORBIDDEN_ACTION_TOKENS:
            if token in flat:
                raise CanonLawViolationError(
                    f"Forbidden hollowing token '{token}' detected in CC0 payload"
                )

    canon_receipt = verify_private_chrome_step(normalized, payload)
    if not canon_receipt.compliant:
        first = canon_receipt.violations[0]
        raise CanonLawViolationError(f"{first.code}: {first.message}")


def verify_cc0_license(
    license_label: str | None,
    license_url: str | None = None,
) -> tuple[bool, str]:
    """Verify asset license metadata strictly indicates CC0 / public domain."""
    combined = f"{license_label or ''} {license_url or ''}".strip()
    if not combined:
        return (False, "missing_license_metadata")

    for pattern in _NON_CC0_REJECT_PATTERNS:
        if pattern.search(combined):
            return (False, f"non_cc0_or_ambiguous_license:{pattern.pattern}")

    for pattern in _CC0_POSITIVE_PATTERNS:
        if pattern.search(combined):
            return (True, "verified_cc0_public_domain")

    return (False, "unrecognized_license_fail_closed")


def detect_tier_b_wall(
    page_signals: Sequence[str] | Mapping[str, Any] | str | None,
) -> str | None:
    """Detect Tier-B human-pause walls (login/MFA, CAPTCHA, KYC, payment)."""
    if page_signals is None:
        return None
    if isinstance(page_signals, str):
        text = page_signals.lower()
    elif isinstance(page_signals, Mapping):
        parts: list[str] = []
        for k, v in page_signals.items():
            parts.append(str(k))
            parts.append(str(v))
        text = " ".join(parts).lower()
    else:
        text = " ".join(str(item) for item in page_signals).lower()

    if not text.strip():
        return None

    for wall_category, markers in _TIER_B_WALL_PATTERNS:
        for marker in markers:
            if marker in text:
                return wall_category
    return None


def _build_default_cc0_steps(asset: CC0AssetSpec) -> list[CC0HardwareStep]:
    """Build the canonical hardware-only browser UI steps for a CC0 asset."""
    steps: list[CC0HardwareStep] = [
        CC0HardwareStep(
            stage="navigate",
            action_type="focus_isolated_window",
            payload={"asset_id": asset.asset_id, "title": asset.title},
        ),
        CC0HardwareStep(
            stage="navigate",
            action_type="key_combo",
            payload={"keys": ["ctrl", "l"], "asset_id": asset.asset_id},
        ),
        CC0HardwareStep(
            stage="navigate",
            action_type="type_text",
            payload={"text": asset.source_url, "asset_id": asset.asset_id},
        ),
        CC0HardwareStep(
            stage="navigate",
            action_type="key_press",
            payload={"key": "Return", "asset_id": asset.asset_id},
        ),
    ]
    if asset.search_query.strip():
        steps.append(
            CC0HardwareStep(
                stage="search",
                action_type="type_text",
                payload={"text": asset.search_query.strip(), "asset_id": asset.asset_id},
            )
        )
        steps.append(
            CC0HardwareStep(
                stage="search",
                action_type="key_press",
                payload={"key": "Return", "asset_id": asset.asset_id},
            )
        )
    steps.append(
        CC0HardwareStep(
            stage="filter",
            action_type="mouse_click",
            payload={"target": "license_filter_cc0", "asset_id": asset.asset_id},
        )
    )
    steps.append(
        CC0HardwareStep(
            stage="license_check",
            action_type="mouse_scroll",
            payload={"delta_y": 240, "target": "license_badge", "asset_id": asset.asset_id},
        )
    )
    steps.extend(asset.extra_steps)
    return steps


def run_private_cc0_workflow(
    asset: CC0AssetSpec,
    *,
    farm: BrowserFarm,
    hardware_driver: HardwareDriver | None = None,
    dry_run: bool = True,
    binary_path: str | Path | None = None,
    staging_dir: str | Path | None = None,
) -> CC0WorkflowResult:
    """Execute a single isolated private Chrome CC0 asset workflow."""
    # Pre-flight launch flag check (mirrors BrowserFarm's Canon Law invariants).
    launch_violations = verify_private_chrome_launch_args(asset.extra_launch_args)
    if launch_violations:
        first = launch_violations[0]
        return CC0WorkflowResult(
            ok=False,
            asset_id=asset.asset_id,
            status="blocked_canon_law",
            lease_id=None,
            staged=False,
            paused=False,
            tier_b_pause_reason=None,
            license_verified=False,
            license_reason="blocked_before_license_check",
            hardware_receipts=(),
            canon_law_violations=tuple(v.message for v in launch_violations),
            timestamp_utc=_utc_now_iso(),
            error=first.message,
        )

    # Pre-flight validate any caller-provided extra steps before provisioning.
    try:
        for step in asset.extra_steps:
            validate_cc0_hardware_step(step.action_type, step.payload)
    except CanonLawViolationError as exc:
        return CC0WorkflowResult(
            ok=False,
            asset_id=asset.asset_id,
            status="blocked_canon_law",
            lease_id=None,
            staged=False,
            paused=False,
            tier_b_pause_reason=None,
            license_verified=False,
            license_reason="blocked_before_license_check",
            hardware_receipts=(),
            canon_law_violations=(str(exc),),
            timestamp_utc=_utc_now_iso(),
            error=str(exc),
        )

    lease = farm.provision_profile(
        agent_id=f"cc0_{asset.asset_id}",
    )
    receipts: list[dict[str, Any]] = []
    try:
        farm.launch_browser(
            lease.lease_id,
            urls=(asset.source_url,),
            binary_path=binary_path,
            dry_run=dry_run,
            extra_args=asset.extra_launch_args,
        )

        spec = TabGroupSpec(
            tab_group_id=f"tg_cc0_{asset.asset_id}",
            title=f"CC0: {asset.title}",
            color="green",
            urls=(asset.source_url,),
            isolated_window=True,
        )
        tab_result = farm.open_tab_group(
            lease.lease_id,
            spec,
            hardware_driver=hardware_driver,
        )
        receipts.extend(tab_result.get("receipts", []))

        # Tier-B human pause gate: check BEFORE any download/staging action.
        wall = detect_tier_b_wall(asset.page_signals)
        if wall is not None:
            return CC0WorkflowResult(
                ok=True,
                asset_id=asset.asset_id,
                status="tier_b_paused",
                lease_id=lease.lease_id,
                staged=False,
                paused=True,
                tier_b_pause_reason=wall,
                license_verified=False,
                license_reason="paused_at_tier_b_wall",
                hardware_receipts=tuple(receipts),
                canon_law_violations=(),
                timestamp_utc=_utc_now_iso(),
            )

        # Execute hardware-only browsing, search, filter, and license-check steps.
        canon_trace: list[PrivateChromeAction] = []
        for step in _build_default_cc0_steps(asset):
            validate_cc0_hardware_step(step.action_type, step.payload)
            canon_trace.append(
                PrivateChromeAction(
                    action_index=len(canon_trace),
                    action_kind=step.action_type,
                    transport="os_hardware",
                    stage=step.stage,
                    target=lease.lease_id,
                    payload=step.payload,
                    read_only=False,
                )
            )
            receipt: HardwareActionReceipt = farm.send_hardware_action(
                lease.lease_id,
                step.action_type,
                step.payload,
                hardware_driver=hardware_driver,
            )
            receipts.append(receipt.to_dict())

        # Strict CC0 / public-domain license verification (fail closed).
        license_ok, license_reason = verify_cc0_license(
            asset.license_label,
            asset.license_url,
        )
        if not license_ok:
            return CC0WorkflowResult(
                ok=False,
                asset_id=asset.asset_id,
                status="rejected_license",
                lease_id=lease.lease_id,
                staged=False,
                paused=False,
                tier_b_pause_reason=None,
                license_verified=False,
                license_reason=license_reason,
                hardware_receipts=tuple(receipts),
                canon_law_violations=(),
                timestamp_utc=_utc_now_iso(),
            )

        # Trigger download via real hardware UI click only.
        download_payload: dict[str, Any] = {
            "target": "download_button",
            "asset_id": asset.asset_id,
            "download_target_name": asset.download_target_name or asset.asset_id,
        }
        if staging_dir is not None:
            download_payload["staging_dir"] = str(Path(staging_dir))
        validate_cc0_hardware_step("mouse_click", download_payload)
        canon_trace.append(
            PrivateChromeAction(
                action_index=len(canon_trace),
                action_kind="mouse_click",
                transport="os_hardware",
                stage="download",
                target=lease.lease_id,
                payload=download_payload,
                read_only=False,
            )
        )
        trace_receipt = verify_private_chrome_canon_compliance(
            canon_trace,
            launch_args=asset.extra_launch_args,
            require_non_empty=True,
        )
        if not trace_receipt.compliant:
            return CC0WorkflowResult(
                ok=False,
                asset_id=asset.asset_id,
                status="blocked_canon_law",
                lease_id=lease.lease_id,
                staged=False,
                paused=False,
                tier_b_pause_reason=None,
                license_verified=False,
                license_reason="blocked_canon_law",
                hardware_receipts=tuple(receipts),
                canon_law_violations=tuple(v.message for v in trace_receipt.violations),
                timestamp_utc=_utc_now_iso(),
                error=trace_receipt.violations[0].message,
            )
        dl_receipt = farm.send_hardware_action(
            lease.lease_id,
            "mouse_click",
            download_payload,
            hardware_driver=hardware_driver,
        )
        receipts.append(dl_receipt.to_dict())

        return CC0WorkflowResult(
            ok=True,
            asset_id=asset.asset_id,
            status="staged",
            lease_id=lease.lease_id,
            staged=True,
            paused=False,
            tier_b_pause_reason=None,
            license_verified=True,
            license_reason=license_reason,
            hardware_receipts=tuple(receipts),
            canon_law_violations=(),
            timestamp_utc=_utc_now_iso(),
        )
    except CanonLawViolationError as exc:
        return CC0WorkflowResult(
            ok=False,
            asset_id=asset.asset_id,
            status="blocked_canon_law",
            lease_id=lease.lease_id,
            staged=False,
            paused=False,
            tier_b_pause_reason=None,
            license_verified=False,
            license_reason="blocked_canon_law",
            hardware_receipts=tuple(receipts),
            canon_law_violations=(str(exc),),
            timestamp_utc=_utc_now_iso(),
            error=str(exc),
        )
    except BrowserFarmError as exc:
        return CC0WorkflowResult(
            ok=False,
            asset_id=asset.asset_id,
            status="error",
            lease_id=lease.lease_id,
            staged=False,
            paused=False,
            tier_b_pause_reason=None,
            license_verified=False,
            license_reason="browser_farm_error",
            hardware_receipts=tuple(receipts),
            canon_law_violations=(),
            timestamp_utc=_utc_now_iso(),
            error=str(exc),
        )
    finally:
        farm.release_profile(lease.lease_id, cleanup_dir=True)


def run_parallel_cc0_workflows(
    assets: Sequence[CC0AssetSpec],
    *,
    farm: BrowserFarm,
    hardware_driver: HardwareDriver | None = None,
    dry_run: bool = True,
    binary_path: str | Path | None = None,
    staging_dir: str | Path | None = None,
    cpu_load_probe: CpuLoadProbe | None = None,
    backpressure_cpu_pct: float = 85.0,
    per_browser_ram_mb: float = 256.0,
) -> dict[str, Any]:
    """Run multiple isolated CC0 asset workflows governed by live headroom.

    No invented concurrency constants are used: batch width is derived strictly
    from live RAM headroom (`probe_browser_headroom`) and CPU load backpressure.
    """
    if not assets:
        return {
            "ok": True,
            "total": 0,
            "staged_count": 0,
            "paused_count": 0,
            "rejected_count": 0,
            "blocked_count": 0,
            "error_count": 0,
            "backpressure_applied": False,
            "effective_concurrency": 0,
            "cpu_load_pct": 0.0,
            "headroom": probe_browser_headroom(per_browser_ram_mb=per_browser_ram_mb).to_dict(),
            "results": [],
        }

    headroom = probe_browser_headroom(per_browser_ram_mb=per_browser_ram_mb)
    load_probe = cpu_load_probe if cpu_load_probe is not None else probe_cpu_load
    raw_load, load_source = load_probe()
    cpu_count = max(1, int(os.cpu_count() or 1))
    cpu_load_pct = round(max(0.0, (float(raw_load) / cpu_count) * 100.0), 2)

    backpressure_applied = cpu_load_pct >= backpressure_cpu_pct
    if backpressure_applied:
        effective_concurrency = 1
    else:
        effective_concurrency = max(1, min(len(assets), headroom.recommended_concurrency))

    def _run_one(item: CC0AssetSpec) -> CC0WorkflowResult:
        return run_private_cc0_workflow(
            item,
            farm=farm,
            hardware_driver=hardware_driver,
            dry_run=dry_run,
            binary_path=binary_path,
            staging_dir=staging_dir,
        )

    results: list[CC0WorkflowResult] = []
    if effective_concurrency <= 1:
        results = [_run_one(item) for item in assets]
    else:
        with ThreadPoolExecutor(max_workers=effective_concurrency) as pool:
            results = list(pool.map(_run_one, assets))

    staged_count = sum(1 for r in results if r.status == "staged")
    paused_count = sum(1 for r in results if r.status == "tier_b_paused")
    rejected_count = sum(1 for r in results if r.status == "rejected_license")
    blocked_count = sum(1 for r in results if r.status == "blocked_canon_law")
    error_count = sum(1 for r in results if r.status == "error")

    return {
        "ok": blocked_count == 0 and error_count == 0,
        "total": len(results),
        "staged_count": staged_count,
        "paused_count": paused_count,
        "rejected_count": rejected_count,
        "blocked_count": blocked_count,
        "error_count": error_count,
        "backpressure_applied": backpressure_applied,
        "effective_concurrency": effective_concurrency,
        "cpu_load_pct": cpu_load_pct,
        "cpu_load_source": load_source,
        "headroom": headroom.to_dict(),
        "results": [r.to_dict() for r in results],
    }


__all__ = [
    "CC0AssetSpec",
    "CC0HardwareStep",
    "CC0WorkflowResult",
    "detect_tier_b_wall",
    "run_parallel_cc0_workflows",
    "run_private_cc0_workflow",
    "validate_cc0_hardware_step",
    "verify_cc0_license",
]
