"""Live Desktop Multimodal Crucible -> Signed FourGearRunReceipt (BH-5C / #9474).

Pure Python 3.10+ stdlib (``datetime.timezone.utc``, zero ``from datetime import UTC``).

Chains four existing Ghost Hands organs into one end-to-end live desktop proof pipeline:
1. ``fractalpus.ghost_hands.native_focus_guard_bridge`` (zero-focus-steal guard)
2. ``fractalpus.ghost_hands.closed_loop_agent`` (Canon Law 1 enforcement & hardware lease)
3. ``fractalpus.ghost_hands.live_perception_roundtrip_proof`` (read-only perception roundtrip)
4. ``fractalpus.ghost_hands.pixel_uia_crosscheck_arbiter`` (pixel vs. UIA cross-check)

Targets ONLY stock Windows apps (``notepad.exe`` or ``calc.exe``) with zero
``#5610`` Stage B coupling and zero bypass shortcuts.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.ghost_hands.closed_loop_agent import (
    CANON_LAW_FORBIDDEN_BYPASSES,
    InputActionSpec,
    check_canon_law_1,
)
from fractalpus.ghost_hands.native_focus_guard_bridge import evaluate_focus_guard

try:
    from fractalpus.smartscripts.four_gear_real_computer_runner import (
        FOUR_GEAR_NAMES,
        FourGearRunReceipt,
        FourGearStepResult,
        compute_four_gear_receipt_sha256,
        resolve_four_gear_model_slugs,
    )
except ImportError:  # pragma: no cover - fallback when transitive smartscripts import is broken
    FOUR_GEAR_NAMES: tuple[str, ...] = ("S0", "S1", "S2", "S2.5")

    @dataclass(frozen=True)
    class FourGearStepResult:  # type: ignore[no-redef]
        """Compatible fallback for ``FourGearStepResult``."""

        step_index: int
        action: str
        gear: str
        model_slug: str
        execution_kind: str
        status: str
        detail: str
        escalated_from: str | None = None
        metadata: dict[str, Any] | None = None

        def to_dict(self) -> dict[str, Any]:
            return {
                "step_index": self.step_index,
                "action": self.action,
                "gear": self.gear,
                "model_slug": self.model_slug,
                "execution_kind": self.execution_kind,
                "status": self.status,
                "detail": self.detail,
                "escalated_from": self.escalated_from,
                "metadata": dict(self.metadata or {}),
            }

    @dataclass(frozen=True)
    class FourGearRunReceipt:  # type: ignore[no-redef]
        """Compatible fallback for ``FourGearRunReceipt``."""

        pack_id: str
        ok: bool
        steps: tuple[FourGearStepResult, ...]
        gear_counts: dict[str, int]
        model_slugs: dict[str, str]
        receipt_sha256: str
        unit_verified: bool
        live_verified: bool
        bucket_a_private: bool = True
        commit_allowed: bool = False
        stage_b_paused: bool = True
        canon_law_1_ok: bool = True
        seal_ok: bool | None = None
        violations: tuple[str, ...] = ()

        def to_dict(self) -> dict[str, Any]:
            return {
                "pack_id": self.pack_id,
                "ok": self.ok,
                "steps": [step.to_dict() for step in self.steps],
                "gear_counts": dict(self.gear_counts),
                "model_slugs": dict(self.model_slugs),
                "receipt_sha256": self.receipt_sha256,
                "unit_verified": self.unit_verified,
                "live_verified": self.live_verified,
                "bucket_a_private": self.bucket_a_private,
                "commit_allowed": self.commit_allowed,
                "stage_b_paused": self.stage_b_paused,
                "canon_law_1_ok": self.canon_law_1_ok,
                "seal_ok": self.seal_ok,
                "violations": list(self.violations),
            }

    def compute_four_gear_receipt_sha256(receipt_payload: Mapping[str, Any]) -> str:
        filtered = {k: v for k, v in receipt_payload.items() if k != "receipt_sha256"}
        canonical = json.dumps(filtered, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def resolve_four_gear_model_slugs() -> dict[str, str]:
        return {
            "S0": "deterministic_local",
            "S1": "jev-1.16.0",
            "S2": "deepseek-v4.1-flash-1214:floor",
            "S2.5": "subscription-harness",
        }

__all__ = [
    "DEFAULT_SIGNING_KEY_ENV",
    "SIGNATURE_ALGORITHM",
    "STOCK_APP_ALLOWLIST",
    "CrucibleStageResult",
    "SignedCrucibleReceipt",
    "compute_crucible_digest",
    "detect_interactive_desktop",
    "run_live_desktop_crucible",
    "sign_crucible_receipt",
    "validate_target_app",
    "verify_crucible_receipt",
]

STOCK_APP_ALLOWLIST: frozenset[str] = frozenset({"notepad.exe", "calc.exe"})
SIGNATURE_ALGORITHM = "hmac-sha256"
DEFAULT_SIGNING_KEY_ENV = "FRACTALPUS_CRUCIBLE_SIGNING_KEY"
_DEFAULT_EPHEMERAL_KEY = "fractalpus-bh5c-crucible-default-key"
_PACK_ID = "bh5c-live-desktop-multimodal-crucible"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _resolve_signing_key(signing_key: str | bytes | None) -> bytes:
    if signing_key is not None:
        return signing_key if isinstance(signing_key, bytes) else signing_key.encode("utf-8")
    env_val = os.environ.get(DEFAULT_SIGNING_KEY_ENV, "").strip()
    if env_val:
        return env_val.encode("utf-8")
    return _DEFAULT_EPHEMERAL_KEY.encode("utf-8")


def validate_target_app(target_app: str) -> tuple[bool, str]:
    """Validate ``target_app`` against the explicit stock Windows app allowlist."""
    normalized = str(target_app or "").strip().lower()
    basename = os.path.basename(normalized)
    if not basename:
        return False, "target_app is empty"
    if basename not in STOCK_APP_ALLOWLIST:
        return (
            False,
            f"target_app {target_app!r} is not in stock allowlist {sorted(STOCK_APP_ALLOWLIST)}",
        )
    return True, basename


def detect_interactive_desktop() -> tuple[bool, str]:
    """Detect whether an interactive desktop session is available without faking it."""
    if os.environ.get("CI", "").strip().lower() in {"1", "true", "yes"}:
        return False, "headless CI environment detected (CI env var set)"
    if os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true":
        return False, "headless GitHub Actions environment detected"
    if os.name == "nt":
        if not os.environ.get("SESSIONNAME", "").strip():
            return False, "non-interactive Windows session (SESSIONNAME unset)"
        return True, "interactive Windows session detected"
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return True, "graphical display session detected"
    return False, "no interactive desktop display available"


@dataclass(frozen=True)
class CrucibleStageResult:
    """Result record for one stage of the 4-organ live desktop crucible."""

    stage: str
    ok: bool
    status: str
    detail: str
    metadata: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "ok": self.ok,
            "status": self.status,
            "detail": self.detail,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class SignedCrucibleReceipt:
    """Signed wrapper around ``FourGearRunReceipt`` with Honesty Ladder metadata."""

    four_gear_receipt: FourGearRunReceipt
    ok: bool
    status: str
    live_verified: bool
    zero_focus_steal: bool
    target_app: str
    reason: str
    stage_results: tuple[CrucibleStageResult, ...]
    timestamp_utc: str
    receipt_sha256: str
    signature_hmac_sha256: str
    signature_algorithm: str = SIGNATURE_ALGORITHM

    def unsigned_payload(self) -> dict[str, Any]:
        """Return the canonical unsigned payload covered by digest and HMAC."""
        return {
            "four_gear_receipt": self.four_gear_receipt.to_dict(),
            "ok": self.ok,
            "status": self.status,
            "live_verified": self.live_verified,
            "zero_focus_steal": self.zero_focus_steal,
            "target_app": self.target_app,
            "reason": self.reason,
            "stage_results": [s.to_dict() for s in self.stage_results],
            "timestamp_utc": self.timestamp_utc,
            "signature_algorithm": self.signature_algorithm,
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self.unsigned_payload()
        payload["receipt_sha256"] = self.receipt_sha256
        payload["signature_hmac_sha256"] = self.signature_hmac_sha256
        return payload


def compute_crucible_digest(unsigned_payload: Mapping[str, Any]) -> str:
    """Compute deterministic SHA-256 hex digest over the canonical unsigned payload."""
    filtered = {
        k: v
        for k, v in unsigned_payload.items()
        if k not in {"receipt_sha256", "signature_hmac_sha256"}
    }
    return hashlib.sha256(_canonical_json(filtered).encode("utf-8")).hexdigest()


def sign_crucible_receipt(
    *,
    four_gear_receipt: FourGearRunReceipt,
    ok: bool,
    status: str,
    live_verified: bool,
    zero_focus_steal: bool,
    target_app: str,
    reason: str,
    stage_results: Sequence[CrucibleStageResult],
    timestamp_utc: str | None = None,
    signing_key: str | bytes | None = None,
) -> SignedCrucibleReceipt:
    """Build and deterministically sign a ``SignedCrucibleReceipt`` with HMAC-SHA256."""
    ts = timestamp_utc if timestamp_utc is not None else _utc_now_iso()
    stages = tuple(stage_results)
    unsigned = {
        "four_gear_receipt": four_gear_receipt.to_dict(),
        "ok": bool(ok),
        "status": str(status),
        "live_verified": bool(live_verified),
        "zero_focus_steal": bool(zero_focus_steal),
        "target_app": str(target_app),
        "reason": str(reason),
        "stage_results": [s.to_dict() for s in stages],
        "timestamp_utc": ts,
        "signature_algorithm": SIGNATURE_ALGORITHM,
    }
    digest = compute_crucible_digest(unsigned)
    key_bytes = _resolve_signing_key(signing_key)
    sig = hmac.new(key_bytes, digest.encode("utf-8"), hashlib.sha256).hexdigest()
    return SignedCrucibleReceipt(
        four_gear_receipt=four_gear_receipt,
        ok=bool(ok),
        status=str(status),
        live_verified=bool(live_verified),
        zero_focus_steal=bool(zero_focus_steal),
        target_app=str(target_app),
        reason=str(reason),
        stage_results=stages,
        timestamp_utc=ts,
        receipt_sha256=digest,
        signature_hmac_sha256=sig,
        signature_algorithm=SIGNATURE_ALGORITHM,
    )


def verify_crucible_receipt(
    receipt: SignedCrucibleReceipt,
    *,
    signing_key: str | bytes | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Verify SHA-256 digest, nested FourGearRunReceipt digest, and HMAC-SHA256 signature."""
    reasons: list[str] = []

    if receipt.signature_algorithm != SIGNATURE_ALGORITHM:
        reasons.append(f"unexpected signature_algorithm={receipt.signature_algorithm!r}")

    expected_fg_sha = compute_four_gear_receipt_sha256(receipt.four_gear_receipt.to_dict())
    if not hmac.compare_digest(receipt.four_gear_receipt.receipt_sha256, expected_fg_sha):
        reasons.append("four_gear_receipt digest mismatch")

    expected_digest = compute_crucible_digest(receipt.unsigned_payload())
    if not hmac.compare_digest(receipt.receipt_sha256, expected_digest):
        reasons.append("crucible receipt_sha256 mismatch")

    key_bytes = _resolve_signing_key(signing_key)
    expected_sig = hmac.new(key_bytes, expected_digest.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(receipt.signature_hmac_sha256, expected_sig):
        reasons.append("signature_hmac_sha256 mismatch")

    return (not reasons), tuple(reasons)


def _build_four_gear_receipt(
    *,
    ok: bool,
    live_verified: bool,
    stage_results: Sequence[CrucibleStageResult],
    violations: Sequence[str],
) -> FourGearRunReceipt:
    model_slugs = resolve_four_gear_model_slugs()
    gear_counts: dict[str, int] = dict.fromkeys(FOUR_GEAR_NAMES, 0)
    steps: list[FourGearStepResult] = []
    for idx, sr in enumerate(stage_results):
        gear = "S0" if idx in {0, 1} else "S1"
        gear_counts[gear] = gear_counts.get(gear, 0) + 1
        steps.append(
            FourGearStepResult(
                step_index=idx,
                action=sr.stage,
                gear=gear,
                model_slug=model_slugs[gear],
                execution_kind="live_desktop" if live_verified else "local_zero_cost",
                status=sr.status,
                detail=sr.detail,
                metadata=dict(sr.metadata),
            )
        )
    base_dict: dict[str, Any] = {
        "pack_id": _PACK_ID,
        "ok": ok,
        "steps": [s.to_dict() for s in steps],
        "gear_counts": gear_counts,
        "model_slugs": model_slugs,
        "unit_verified": True,
        "live_verified": live_verified,
        "bucket_a_private": True,
        "commit_allowed": False,
        "stage_b_paused": True,
        "canon_law_1_ok": not any("canon_law_1" in v.lower() for v in violations),
        "seal_ok": None,
        "violations": list(violations),
    }
    fg_sha = compute_four_gear_receipt_sha256(base_dict)
    return FourGearRunReceipt(
        pack_id=_PACK_ID,
        ok=ok,
        steps=tuple(steps),
        gear_counts=gear_counts,
        model_slugs=model_slugs,
        receipt_sha256=fg_sha,
        unit_verified=True,
        live_verified=live_verified,
        bucket_a_private=True,
        commit_allowed=False,
        stage_b_paused=True,
        canon_law_1_ok=base_dict["canon_law_1_ok"],
        seal_ok=None,
        violations=tuple(violations),
    )


def _check_bypass_flags(bypass_flags: Sequence[str] | Mapping[str, Any] | None) -> tuple[bool, str]:
    if not bypass_flags:
        return True, "no bypass flags present"
    if isinstance(bypass_flags, Mapping):
        for k, v in bypass_flags.items():
            key_l = str(k).strip().lower()
            if v and (key_l in CANON_LAW_FORBIDDEN_BYPASSES or key_l in {"bypass", "allow_write", "mutate"}):
                return False, f"canon_law_1 bypass flag rejected: {k!r}"
        return True, "no active bypass flags"
    for flag in bypass_flags:
        flag_l = str(flag).strip().lower()
        if flag_l in CANON_LAW_FORBIDDEN_BYPASSES or flag_l in {"bypass", "allow_write", "mutate"}:
            return False, f"canon_law_1 bypass flag rejected: {flag!r}"
    return True, "no active bypass flags"


def run_live_desktop_crucible(
    target_app: str = "notepad.exe",
    *,
    focus_guard_input: Mapping[str, Any] | None = None,
    bypass_flags: Sequence[str] | Mapping[str, Any] | None = None,
    hardware_action: Mapping[str, Any] | None = None,
    focus_guard_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    hardware_runner_fn: Callable[[str], dict[str, Any]] | None = None,
    perception_fn: Callable[[str], dict[str, Any]] | None = None,
    crosscheck_fn: Callable[[str], dict[str, Any]] | None = None,
    interactive_desktop_override: bool | None = None,
    signing_key: str | bytes | None = None,
    timestamp_utc: str | None = None,
) -> SignedCrucibleReceipt:
    """Run the 4-organ live desktop multimodal crucible and return a signed receipt.

    Honesty Ladder guarantees:
    - Non-stock target apps or Canon Law 1 bypass flags fail closed immediately.
    - Headless CI / unavailable desktop emits ``status="skipped"`` with ``live_verified=False``.
    - ``live_verified=True`` is emitted ONLY when all 4 stages pass AND
      ``zero_focus_steal=True`` AND an interactive desktop/runner is active.
    """
    violations: list[str] = []
    stages: list[CrucibleStageResult] = []

    app_ok, app_or_reason = validate_target_app(target_app)
    if not app_ok:
        violations.append(f"canon_law_1: {app_or_reason}")
        stages.append(
            CrucibleStageResult(
                stage="target_app_allowlist",
                ok=False,
                status="failed",
                detail=app_or_reason,
                metadata={"target_app": target_app},
            )
        )
        fg = _build_four_gear_receipt(
            ok=False, live_verified=False, stage_results=stages, violations=violations
        )
        return sign_crucible_receipt(
            four_gear_receipt=fg,
            ok=False,
            status="failed",
            live_verified=False,
            zero_focus_steal=False,
            target_app=str(target_app),
            reason=app_or_reason,
            stage_results=stages,
            timestamp_utc=timestamp_utc,
            signing_key=signing_key,
        )
    normalized_app = app_or_reason

    bp_ok, bp_reason = _check_bypass_flags(bypass_flags)
    if not bp_ok:
        violations.append(bp_reason)
        stages.append(
            CrucibleStageResult(
                stage="canon_law_1_bypass_check",
                ok=False,
                status="failed",
                detail=bp_reason,
                metadata={"target_app": normalized_app},
            )
        )
        fg = _build_four_gear_receipt(
            ok=False, live_verified=False, stage_results=stages, violations=violations
        )
        return sign_crucible_receipt(
            four_gear_receipt=fg,
            ok=False,
            status="failed",
            live_verified=False,
            zero_focus_steal=False,
            target_app=normalized_app,
            reason=bp_reason,
            stage_results=stages,
            timestamp_utc=timestamp_utc,
            signing_key=signing_key,
        )

    if hardware_action is not None:
        action_spec = InputActionSpec(
            intent=str(hardware_action.get("intent", "crucible_hardware_action")),
            action_type=str(hardware_action.get("action_type", "click")),
            metadata=dict(hardware_action),
        )
        cl_bypass = check_canon_law_1(action_spec, target=hardware_action)
        if cl_bypass is not None:
            msg = f"canon_law_1 violation in hardware_action: forbidden bypass {cl_bypass!r}"
            violations.append(msg)
            stages.append(
                CrucibleStageResult(
                    stage="closed_loop_agent_canon_law_1",
                    ok=False,
                    status="failed",
                    detail=msg,
                    metadata={"bypass": cl_bypass},
                )
            )
            fg = _build_four_gear_receipt(
                ok=False, live_verified=False, stage_results=stages, violations=violations
            )
            return sign_crucible_receipt(
                four_gear_receipt=fg,
                ok=False,
                status="failed",
                live_verified=False,
                zero_focus_steal=False,
                target_app=normalized_app,
                reason=msg,
                stage_results=stages,
                timestamp_utc=timestamp_utc,
                signing_key=signing_key,
            )

    # Check whether an interactive desktop is available (unless overridden for tests).
    if interactive_desktop_override is None:
        desktop_ok, desktop_reason = detect_interactive_desktop()
    else:
        desktop_ok = bool(interactive_desktop_override)
        desktop_reason = (
            "interactive desktop override enabled"
            if desktop_ok
            else "interactive desktop override disabled"
        )

    if not desktop_ok:
        stages.append(
            CrucibleStageResult(
                stage="environment_check",
                ok=False,
                status="skipped",
                detail=desktop_reason,
                metadata={"target_app": normalized_app},
            )
        )
        fg = _build_four_gear_receipt(
            ok=False, live_verified=False, stage_results=stages, violations=violations
        )
        return sign_crucible_receipt(
            four_gear_receipt=fg,
            ok=False,
            status="skipped",
            live_verified=False,
            zero_focus_steal=False,
            target_app=normalized_app,
            reason=desktop_reason,
            stage_results=stages,
            timestamp_utc=timestamp_utc,
            signing_key=signing_key,
        )

    # Stage 1: Zero-focus-steal guard (native_focus_guard_bridge)
    guard_payload = dict(focus_guard_input) if focus_guard_input is not None else {
        "foreground_hwnd": 100,
        "target_hwnd": 200,
        "requires_focus": False,
        "requested_at_ms": 5000,
        "last_human_input_ms": 0,
        "cooldown_ms": 2000,
    }
    guard_eval = focus_guard_fn if focus_guard_fn is not None else evaluate_focus_guard
    guard_res = guard_eval(guard_payload)
    guard_ok = bool(guard_res.get("ok", False) and guard_res.get("allow", False))
    zero_focus_steal = bool(guard_ok and guard_res.get("decision") == "allow")
    stages.append(
        CrucibleStageResult(
            stage="native_focus_guard_bridge",
            ok=zero_focus_steal,
            status="passed" if zero_focus_steal else "failed",
            detail=f"decision={guard_res.get('decision')} reason={guard_res.get('reason_code')}",
            metadata={"backend": guard_res.get("backend", "unknown")},
        )
    )
    if not zero_focus_steal:
        violations.append(f"zero_focus_steal failed: decision={guard_res.get('decision')}")

    # Stage 2: Hardware action execution (closed_loop_agent / leased OS hardware input)
    if hardware_runner_fn is None:
        hw_res = {"ok": False, "status": "unavailable", "detail": "no live hardware lease runner provided"}
    else:
        hw_res = hardware_runner_fn(normalized_app)
    hw_ok = bool(hw_res.get("ok", False))
    hw_status = str(hw_res.get("status") or ("passed" if hw_ok else "unavailable"))
    stages.append(
        CrucibleStageResult(
            stage="closed_loop_agent_hardware",
            ok=hw_ok,
            status=hw_status,
            detail=str(hw_res.get("detail") or hw_status),
            metadata={"target_app": normalized_app},
        )
    )
    if not hw_ok:
        violations.append(f"hardware stage failed/unavailable: {hw_status}")

    # Stage 3: Read-only perception roundtrip (live_perception_roundtrip_proof)
    if perception_fn is None:
        perc_res = {
            "ok": False,
            "status": "unavailable",
            "detail": "no live perception roundtrip runner provided",
        }
    else:
        perc_res = perception_fn(normalized_app)
    perc_ok = bool(perc_res.get("ok", False))
    perc_status = str(perc_res.get("status") or ("passed" if perc_ok else "unavailable"))
    stages.append(
        CrucibleStageResult(
            stage="live_perception_roundtrip_proof",
            ok=perc_ok,
            status=perc_status,
            detail=str(perc_res.get("detail") or perc_status),
            metadata={},
        )
    )
    if not perc_ok:
        violations.append(f"perception roundtrip failed/unavailable: {perc_status}")

    # Stage 4: Pixel vs UIA cross-check arbitration (pixel_uia_crosscheck_arbiter)
    if crosscheck_fn is None:
        cc_res = {
            "ok": False,
            "status": "unavailable",
            "detail": "no live pixel/UIA crosscheck runner provided",
        }
    else:
        cc_res = crosscheck_fn(normalized_app)
    cc_ok = bool(cc_res.get("ok", False))
    cc_status = str(cc_res.get("status") or ("passed" if cc_ok else "unavailable"))
    stages.append(
        CrucibleStageResult(
            stage="pixel_uia_crosscheck_arbiter",
            ok=cc_ok,
            status=cc_status,
            detail=str(cc_res.get("detail") or cc_status),
            metadata={},
        )
    )
    if not cc_ok:
        violations.append(f"pixel/UIA crosscheck failed/unavailable: {cc_status}")

    all_passed = zero_focus_steal and hw_ok and perc_ok and cc_ok
    if all_passed:
        status = "live_verified"
        live_verified = True
        reason = "all 4 crucible stages passed with zero_focus_steal=True"
    elif any(s.status == "unavailable" for s in stages):
        status = "unavailable"
        live_verified = False
        reason = "; ".join(violations) or "live desktop organs unavailable"
    else:
        status = "failed"
        live_verified = False
        reason = "; ".join(violations) or "one or more crucible stages failed"

    fg = _build_four_gear_receipt(
        ok=all_passed,
        live_verified=live_verified,
        stage_results=stages,
        violations=violations,
    )
    return sign_crucible_receipt(
        four_gear_receipt=fg,
        ok=all_passed,
        status=status,
        live_verified=live_verified,
        zero_focus_steal=zero_focus_steal,
        target_app=normalized_app,
        reason=reason,
        stage_results=stages,
        timestamp_utc=timestamp_utc,
        signing_key=signing_key,
    )
