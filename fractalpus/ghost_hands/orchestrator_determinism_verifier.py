"""Ghost Hands Orchestrator Step-Determinism & Zero-Bypass Verifier (GY-2, Issue #9219).

Verifies:
1. Canonical deterministic ``SHA-384`` fingerprints over orchestrator step-plan transcripts.
2. Replay determinism by comparing baseline vs replay transcript fingerprints, step ordering,
   and canonical step payloads (excluding wall-clock timestamps).
3. Fail-closed detection of Canon Law 1 banned bypass/hollowing shortcuts — reusing
   :data:`BANNED_SHORTCUT_PATTERNS` from :mod:`fractalpus.ghost_hands.hardware_choreographer`
   plus orchestrator action/flag/transport checks — reporting exact ``step_index`` and
   structured violation ``code``.

Invariants:
- 100% pure-Python stdlib; zero external runtime dependencies.
- Python 3.10+ compatible: uses ``datetime.timezone.utc`` (never ``datetime.UTC``).
- Uses ``hashlib.sha384`` exclusively for all digests.
- ``rail=False``; zero Stage B (#5610) touch.
- Zero ``INVENTED_CAP`` concurrency constants and zero machine-local paths/usernames.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.ghost_hands.hardware_choreographer import BANNED_SHORTCUT_PATTERNS

__all__ = [
    "EXTRA_BYPASS_PATTERNS",
    "FORBIDDEN_HOLLOWING_ACTIONS",
    "FORBIDDEN_HOLLOWING_FLAGS",
    "HOLLOWING_MODE_KEYS",
    "DeterminismViolation",
    "OrchestratorDeterminismReceipt",
    "OrchestratorStepRecord",
    "compute_orchestrator_transcript_sha384",
    "detect_step_bypass_violations",
    "verify_orchestrator_determinism",
]

# Canon Law 1: hard-banned hollowing / non-hardware mutation shortcuts.
FORBIDDEN_HOLLOWING_ACTIONS: frozenset[str] = frozenset(
    {
        "bpy",
        "python_script_bypass",
        "background_script_bypass",
        "fluidsynth",
        "headless_render",
        "renderproject",
        "wm_settext",
        "cdp_eval",
        "runtime_evaluate",
        "dom_inject",
        "script_inject",
        "osc_bypass",
        "osc_send",
        "rpc_bypass",
        "rpc_call",
        "curl_download",
        "urllib_download",
        "ax_write",
        "uia_write",
    }
)
FORBIDDEN_HOLLOWING_FLAGS: frozenset[str] = frozenset(
    {
        "hollowing",
        "bypass_hardware",
        "allow_ax_write",
        "use_bpy",
        "use_cdp_eval",
        "use_wm_settext",
        "use_osc_bypass",
        "use_rpc_bypass",
    }
)
HOLLOWING_MODE_KEYS: tuple[str, ...] = ("mutation_mode", "backend", "transport")

# Additional generic Canon Law 1 bypass patterns beyond hardware_choreographer.
EXTRA_BYPASS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "BYPASS_BLENDER_BACKGROUND",
        re.compile(r"--background\s+--python\b", re.IGNORECASE),
    ),
    (
        "BYPASS_RENDER_PROJECT",
        re.compile(r"(?:^|\s)-renderproject\b", re.IGNORECASE),
    ),
    (
        "BYPASS_CDP_RUNTIME_EVAL",
        re.compile(
            r"\bcdp[\s_-]*(?:js|javascript)?[\s_-]*(?:inject(?:ion)?|eval(?:uate)?)\b"
            r"|\bruntime[_.]evaluate\b",
            re.IGNORECASE,
        ),
    ),
    (
        "BYPASS_PRIVATE_OSC_RPC",
        re.compile(
            r"\bosc://|\bprivate[\s_-]+(?:osc|rpc)\b"
            r"|\b(?:osc|rpc)[\s_-]*(?:bypass|inject|driver|send|call)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "BYPASS_DOWNLOAD_CLI",
        re.compile(r"\b(?:curl|urllib)_download\b|\burllib\.request\b", re.IGNORECASE),
    ),
)

_PATTERN_CODE_MAP: dict[str, str] = {
    "bpy": "BYPASS_BPY",
    "headless_background": "BYPASS_HEADLESS_BACKGROUND",
    "fluidsynth": "BYPASS_FLUIDSYNTH",
    "render_project_flag": "BYPASS_RENDER_PROJECT",
    "curl": "BYPASS_CURL_DOWNLOAD",
    "urllib": "BYPASS_URLLIB_DOWNLOAD",
    "runtime_evaluate": "BYPASS_CDP_RUNTIME_EVAL",
    "wm_settext": "BYPASS_WM_SETTEXT",
    "private_osc_rpc_bypass": "BYPASS_PRIVATE_OSC_RPC",
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _is_valid_sha384_hex(digest: str) -> bool:
    return len(digest) == 96 and all(ch in "0123456789abcdef" for ch in digest)


@dataclass(frozen=True)
class OrchestratorStepRecord:
    """Single recorded orchestrator step for determinism and zero-bypass verification."""

    step_index: int
    seat_id: str
    agent_id: str
    action_type: str
    intent: str = ""
    target: str = ""
    surface: str = "desktop"
    command: str = ""
    args: tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)
    hardware_verified: bool = True
    timestamp: str = field(default_factory=_utc_now_iso)

    def to_canonical_dict(self) -> dict[str, Any]:
        """Return canonical step representation excluding wall-clock timestamp."""
        return {
            "step_index": int(self.step_index),
            "seat_id": self.seat_id,
            "agent_id": self.agent_id,
            "action_type": self.action_type.strip().lower(),
            "intent": self.intent.strip(),
            "target": self.target,
            "surface": self.surface.strip().lower(),
            "command": self.command,
            "args": list(self.args),
            "metadata": dict(self.metadata) if self.metadata else {},
            "hardware_verified": bool(self.hardware_verified),
        }

    def to_dict(self) -> dict[str, Any]:
        """Return full serializable step dictionary including UTC timestamp."""
        data = self.to_canonical_dict()
        data["timestamp"] = self.timestamp
        return data


@dataclass(frozen=True)
class DeterminismViolation:
    """Structured violation emitted when step determinism or Canon Law 1 fails."""

    step_index: int | None
    code: str
    message: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "code": self.code,
            "message": self.message,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class OrchestratorDeterminismReceipt:
    """Immutable SHA-384 step-determinism and Canon Law 1 zero-bypass receipt."""

    deterministic: bool
    compliant: bool
    sha384_digest: str
    violations: tuple[DeterminismViolation, ...]
    step_count: int
    verified_at: str = field(default_factory=_utc_now_iso)
    baseline_sha384: str | None = None

    @property
    def ok(self) -> bool:
        """Return ``True`` only when both deterministic and Canon Law 1 compliant."""
        return self.deterministic and self.compliant

    def to_dict(self) -> dict[str, Any]:
        return {
            "deterministic": self.deterministic,
            "compliant": self.compliant,
            "ok": self.ok,
            "sha384_digest": self.sha384_digest,
            "baseline_sha384": self.baseline_sha384,
            "violations": [v.to_dict() for v in self.violations],
            "step_count": self.step_count,
            "verified_at": self.verified_at,
        }


def compute_orchestrator_transcript_sha384(
    steps: Sequence[OrchestratorStepRecord],
) -> str:
    """Compute canonical ``SHA-384`` hex digest over an orchestrator step transcript."""
    payload = _canonical_json([step.to_canonical_dict() for step in steps])
    return hashlib.sha384(payload.encode("utf-8")).hexdigest()


def detect_step_bypass_violations(
    step: OrchestratorStepRecord,
) -> tuple[DeterminismViolation, ...]:
    """Return Canon Law 1 bypass violations for one step (empty tuple means compliant)."""
    violations: list[DeterminismViolation] = []
    seen_codes: set[str] = set()

    def _add(code: str, message: str, detail: str = "") -> None:
        if code in seen_codes:
            return
        seen_codes.add(code)
        violations.append(
            DeterminismViolation(
                step_index=step.step_index,
                code=code,
                message=message,
                detail=detail,
            )
        )

    normalized_action = step.action_type.strip().lower()
    if normalized_action in FORBIDDEN_HOLLOWING_ACTIONS:
        _add(
            f"BYPASS_ACTION_{normalized_action.upper()}",
            (
                f"Canon Law 1 violation: action_type '{normalized_action}' is a "
                "forbidden non-hardware hollowing shortcut."
            ),
            detail=normalized_action,
        )

    metadata = step.metadata if isinstance(step.metadata, Mapping) else {}
    for flag in FORBIDDEN_HOLLOWING_FLAGS:
        if metadata.get(flag) is True:
            _add(
                f"BYPASS_FLAG_{flag.upper()}",
                (
                    f"Canon Law 1 violation: metadata flag '{flag}=True' requests a "
                    "forbidden non-hardware hollowing shortcut."
                ),
                detail=flag,
            )

    for key in HOLLOWING_MODE_KEYS:
        val = metadata.get(key)
        if isinstance(val, str) and val.strip().lower() in FORBIDDEN_HOLLOWING_ACTIONS:
            norm_val = val.strip().lower()
            _add(
                f"BYPASS_MODE_{norm_val.upper()}",
                (
                    f"Canon Law 1 violation: metadata {key}='{norm_val}' is a "
                    "forbidden non-hardware hollowing shortcut."
                ),
                detail=f"{key}={norm_val}",
            )

    if not step.hardware_verified:
        _add(
            "UNVERIFIED_NON_HARDWARE_ACTION",
            f"Canon Law 1 violation: step {step.step_index} is not hardware_verified.",
            detail="hardware_verified=False",
        )

    fragments: list[str] = [
        normalized_action,
        step.intent,
        step.target,
        step.surface,
        step.command,
        " ".join(step.args),
    ]
    if metadata:
        fragments.append(_canonical_json(dict(metadata)))
    haystack = " ".join(part for part in fragments if part)

    for rule_name, pattern in BANNED_SHORTCUT_PATTERNS:
        if pattern.search(haystack):
            code = _PATTERN_CODE_MAP.get(rule_name, f"BYPASS_{rule_name.upper()}")
            _add(
                code,
                (
                    f"Canon Law 1 violation: step {step.step_index} matched banned "
                    f"bypass rule '{rule_name}'."
                ),
                detail=rule_name,
            )

    for code, pattern in EXTRA_BYPASS_PATTERNS:
        if pattern.search(haystack):
            _add(
                code,
                (
                    f"Canon Law 1 violation: step {step.step_index} matched banned "
                    f"bypass pattern '{code}'."
                ),
                detail=code,
            )

    return tuple(violations)


def _check_ordering(
    steps: Sequence[OrchestratorStepRecord],
    *,
    prefix: str = "",
) -> list[DeterminismViolation]:
    """Validate non-negative, strictly monotonic ``step_index`` ordering."""
    issues: list[DeterminismViolation] = []
    prev_idx: int | None = None
    for pos, step in enumerate(steps):
        if step.step_index < 0:
            issues.append(
                DeterminismViolation(
                    step_index=step.step_index,
                    code=f"{prefix}NEGATIVE_STEP_INDEX",
                    message=f"Step at position {pos} has negative step_index {step.step_index}.",
                    detail=f"pos={pos}",
                )
            )
        elif prev_idx is not None and step.step_index <= prev_idx:
            issues.append(
                DeterminismViolation(
                    step_index=step.step_index,
                    code=f"{prefix}NON_MONOTONIC_STEP_ORDER",
                    message=(
                        f"Step ordering violation: step_index {step.step_index} "
                        f"does not follow {prev_idx}."
                    ),
                    detail=f"{prev_idx}->{step.step_index}",
                )
            )
        prev_idx = step.step_index
    return issues


def _diff_step_payloads(
    baseline: Sequence[OrchestratorStepRecord],
    replay: Sequence[OrchestratorStepRecord],
) -> list[DeterminismViolation]:
    """Identify length, ordering, or canonical payload drift between baseline and replay."""
    issues: list[DeterminismViolation] = []
    if len(baseline) != len(replay):
        issues.append(
            DeterminismViolation(
                step_index=None,
                code="REPLAY_LENGTH_MISMATCH",
                message=(
                    f"Replay step count mismatch: baseline={len(baseline)}, "
                    f"replay={len(replay)}."
                ),
                detail=f"{len(baseline)}!={len(replay)}",
            )
        )

    for pos, (b_step, r_step) in enumerate(zip(baseline, replay, strict=False)):
        b_canon = b_step.to_canonical_dict()
        r_canon = r_step.to_canonical_dict()
        if b_canon == r_canon:
            continue
        if b_canon["step_index"] != r_canon["step_index"]:
            issues.append(
                DeterminismViolation(
                    step_index=r_step.step_index,
                    code="REPLAY_ORDER_MISMATCH",
                    message=(
                        f"Replay ordering drift at position {pos}: "
                        f"baseline step_index={b_step.step_index}, "
                        f"replay step_index={r_step.step_index}."
                    ),
                    detail=f"pos={pos}:{b_step.step_index}!={r_step.step_index}",
                )
            )
        else:
            changed_fields = sorted(
                k for k in b_canon if b_canon.get(k) != r_canon.get(k)
            )
            issues.append(
                DeterminismViolation(
                    step_index=r_step.step_index,
                    code="REPLAY_PAYLOAD_DRIFT",
                    message=(
                        f"Replay payload drift at step_index={r_step.step_index} "
                        f"in fields: {', '.join(changed_fields)}."
                    ),
                    detail=",".join(changed_fields),
                )
            )
    return issues


def verify_orchestrator_determinism(
    steps: Sequence[OrchestratorStepRecord],
    *,
    replay_steps: Sequence[OrchestratorStepRecord] | None = None,
    baseline_sha384: str | None = None,
    verified_at: str | None = None,
) -> OrchestratorDeterminismReceipt:
    """Verify orchestrator step-plan SHA-384 determinism and Canon Law 1 compliance.

    Fails closed on:
    - Empty transcripts (``EMPTY_TRANSCRIPT`` / ``EMPTY_REPLAY_TRANSCRIPT``)
    - Negative or non-monotonic ``step_index`` ordering
    - Replay step count, ordering, payload, or ``SHA-384`` digest mismatch
    - Invalid or mismatched ``baseline_sha384`` digest
    - Any Canon Law 1 banned bypass/hollowing action, flag, mode, or pattern
    """
    ts = verified_at if verified_at is not None else _utc_now_iso()
    determinism_violations: list[DeterminismViolation] = []
    compliance_violations: list[DeterminismViolation] = []

    if not steps:
        determinism_violations.append(
            DeterminismViolation(
                step_index=None,
                code="EMPTY_TRANSCRIPT",
                message="Orchestrator step transcript is empty.",
            )
        )
        return OrchestratorDeterminismReceipt(
            deterministic=False,
            compliant=True,
            sha384_digest=hashlib.sha384(b"[]").hexdigest(),
            violations=tuple(determinism_violations),
            step_count=0,
            verified_at=ts,
            baseline_sha384=baseline_sha384,
        )

    determinism_violations.extend(_check_ordering(steps))
    for step in steps:
        compliance_violations.extend(detect_step_bypass_violations(step))

    sha384_digest = compute_orchestrator_transcript_sha384(steps)

    if replay_steps is not None:
        if not replay_steps:
            determinism_violations.append(
                DeterminismViolation(
                    step_index=None,
                    code="EMPTY_REPLAY_TRANSCRIPT",
                    message="Replay orchestrator step transcript is empty.",
                )
            )
        else:
            determinism_violations.extend(_check_ordering(replay_steps, prefix="REPLAY_"))
            for r_step in replay_steps:
                compliance_violations.extend(detect_step_bypass_violations(r_step))
            replay_digest = compute_orchestrator_transcript_sha384(replay_steps)
            if replay_digest != sha384_digest:
                determinism_violations.extend(_diff_step_payloads(steps, replay_steps))
                determinism_violations.append(
                    DeterminismViolation(
                        step_index=None,
                        code="REPLAY_DIGEST_MISMATCH",
                        message=(
                            f"Replay SHA-384 digest mismatch: "
                            f"baseline={sha384_digest[:16]} != replay={replay_digest[:16]}."
                        ),
                        detail=f"{sha384_digest[:16]}!={replay_digest[:16]}",
                    )
                )

    normalized_baseline: str | None = None
    if baseline_sha384 is not None:
        normalized_baseline = baseline_sha384.strip().lower()
        if not _is_valid_sha384_hex(normalized_baseline):
            determinism_violations.append(
                DeterminismViolation(
                    step_index=None,
                    code="INVALID_BASELINE_SHA384",
                    message="baseline_sha384 must be a 96-character lowercase hex SHA-384 digest.",
                )
            )
        elif sha384_digest != normalized_baseline:
            determinism_violations.append(
                DeterminismViolation(
                    step_index=None,
                    code="BASELINE_DIGEST_MISMATCH",
                    message=(
                        f"Baseline SHA-384 digest mismatch: "
                        f"actual={sha384_digest[:16]} != expected={normalized_baseline[:16]}."
                    ),
                    detail=f"{sha384_digest[:16]}!={normalized_baseline[:16]}",
                )
            )

    all_violations = tuple(determinism_violations) + tuple(compliance_violations)
    deterministic = len(determinism_violations) == 0
    compliant = len(compliance_violations) == 0

    return OrchestratorDeterminismReceipt(
        deterministic=deterministic,
        compliant=compliant,
        sha384_digest=sha384_digest,
        violations=all_violations,
        step_count=len(steps),
        verified_at=ts,
        baseline_sha384=normalized_baseline,
    )
