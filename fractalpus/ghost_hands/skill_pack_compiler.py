"""Autonomous Vision-Motor Skill Compiler -> ``smartscript-depot`` Pack Publisher.

Compiles verified multi-step hardware-input trajectories + mandatory
``deopt_policy`` guards into signed ``StaticProofCertificateV1`` skill packs
ready for cross-repo inheritance.

Invariants:
- 100% lazy ``smartscript-depot`` integration via
  ``fractalpus.bridges.ssdepot_v040_adapter`` (zero top-level
  ``import smartscript_depot``) with deterministic sterile fallback.
- Fail-closed Canon Law 1 purity enforcement (exit code 3) reusing
  ``fractalpus.ghost_hands.input_purity_gate`` and
  ``fractalpus.ghost_hands.purity_auditor``.
- Mandatory non-empty ``deopt_policy`` on every compiled pack.
- Zero invented caps (no ``MAX_STEPS``, ``MAX_PACKS``, or ``MAX_WORKERS``).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.bridges.ssdepot_v040_adapter import (
    create_depot,
    create_pack_registry,
    is_depot_available,
    verify_manifest_certificate,
)
from fractalpus.ghost_hands.input_purity_gate import (
    BANNED_BACKENDS,
    INPUT_PURITY_EXIT_CODE,
    VALID_HARDWARE_ACTIONS,
    InputPurityVerdict,
    InputPurityViolation,
)
from fractalpus.ghost_hands.purity_auditor import (
    EXTENDED_VALID_HARDWARE_BACKENDS,
    _scan_all_shortcuts,
)

SKILL_PACK_SCHEMA_VERSION = "vision_motor_skill_pack.v1"
CERTIFICATE_SCHEMA_VERSION = "static_proof_certificate.v1"
DEFAULT_SIGNING_KEY = "fractalpus.ghost_hands.skill_pack_compiler.v1"

_SAFE_PACK_ID_RE = re.compile(r"[^a-zA-Z0-9._-]+")


class SkillPackCompileError(RuntimeError):
    """Raised when a skill pack fails schema, deopt_policy, or integrity checks."""

    exit_code: int = 1

    def __init__(self, message: str, *, violations: Sequence[str] = (), exit_code: int = 1) -> None:
        self.violations = tuple(dict.fromkeys(violations))
        self.exit_code = exit_code
        super().__init__(message)


class SkillPackPurityError(InputPurityViolation):
    """Raised when a trajectory violates Canon Law 1 hardware-input purity (exit 3)."""

    exit_code: int = INPUT_PURITY_EXIT_CODE


@dataclass(frozen=True)
class SkillPackVerificationResult:
    """Structured result of verifying a compiled vision-motor skill pack."""

    ok: bool
    exit_code: int
    pack_id: str
    digest_valid: bool
    signature_valid: bool
    purity_valid: bool
    deopt_policy_valid: bool
    calls_ssdepot: bool
    fallback_mode: str
    violations: tuple[str, ...]
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "pack_id": self.pack_id,
            "digest_valid": self.digest_valid,
            "signature_valid": self.signature_valid,
            "purity_valid": self.purity_valid,
            "deopt_policy_valid": self.deopt_policy_valid,
            "calls_ssdepot": self.calls_ssdepot,
            "fallback_mode": self.fallback_mode,
            "violations": list(self.violations),
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class SkillPackPublishResult:
    """Structured result of publishing a verified skill pack to a depot directory."""

    ok: bool
    pack_id: str
    pack_path: str
    depot_dir: str
    digest_sha256: str
    calls_ssdepot: bool
    fallback_mode: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "pack_id": self.pack_id,
            "pack_path": self.pack_path,
            "depot_dir": self.depot_dir,
            "digest_sha256": self.digest_sha256,
            "calls_ssdepot": self.calls_ssdepot,
            "fallback_mode": self.fallback_mode,
        }


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _compute_digest(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _compute_signature(digest_sha256: str, signing_key: str) -> str:
    return hmac.new(
        signing_key.encode("utf-8"),
        digest_sha256.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _sanitize_pack_id(raw_id: str) -> str:
    cleaned = _SAFE_PACK_ID_RE.sub("-", raw_id.strip()).strip(".-_")
    return cleaned or "unnamed-skill-pack"


def validate_deopt_policy(deopt_policy: Any) -> tuple[bool, list[str], list[str]]:
    """Validate mandatory ``deopt_policy`` guard configuration (fail-closed)."""
    if not isinstance(deopt_policy, Mapping) or not deopt_policy:
        return (
            False,
            ["MISSING_DEOPT_POLICY"],
            ["deopt_policy is required and must be a non-empty mapping"],
        )

    violations: list[str] = []
    reasons: list[str] = []

    triggers = deopt_policy.get("triggers")
    if not isinstance(triggers, Sequence) or isinstance(triggers, (str, bytes)) or len(triggers) == 0:
        violations.append("MISSING_DEOPT_TRIGGERS")
        reasons.append("deopt_policy.triggers must be a non-empty list of trigger names")
    else:
        invalid_triggers = [t for t in triggers if not isinstance(t, str) or not t.strip()]
        if invalid_triggers:
            violations.append("INVALID_DEOPT_TRIGGERS")
            reasons.append("deopt_policy.triggers must contain only non-empty strings")

    fallback_action = (
        deopt_policy.get("fallback_action")
        or deopt_policy.get("fallback")
        or deopt_policy.get("on_deopt")
    )
    if not isinstance(fallback_action, str) or not fallback_action.strip():
        violations.append("MISSING_DEOPT_FALLBACK")
        reasons.append("deopt_policy must define a non-empty fallback_action (or fallback/on_deopt)")

    return len(violations) == 0, violations, reasons


def _extract_steps(trajectory: Mapping[str, Any] | Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]] | None:
    if isinstance(trajectory, Mapping):
        for key in ("steps", "hardware_input_events", "input_events", "events"):
            val = trajectory.get(key)
            if isinstance(val, list):
                return val
        return None
    if isinstance(trajectory, Sequence) and not isinstance(trajectory, (str, bytes)):
        return list(trajectory)
    return None


def validate_trajectory_purity(
    trajectory: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> InputPurityVerdict:
    """Enforce Canon Law 1 hardware-input purity across a multi-step trajectory."""
    container: Mapping[str, Any] = (
        trajectory if isinstance(trajectory, Mapping) else {"steps": list(trajectory)}
    )
    steps = _extract_steps(trajectory)

    violations: list[str] = []
    reasons: list[str] = []

    shortcut_hits = _scan_all_shortcuts(container)
    for code, msg in shortcut_hits:
        violations.append(code)
        reasons.append(msg)

    if steps is None:
        violations.append("MISSING_TRAJECTORY_STEPS")
        reasons.append("trajectory must contain a non-empty list of hardware-input steps")
        return InputPurityVerdict(
            ok=False,
            exit_code=INPUT_PURITY_EXIT_CODE,
            violations=tuple(dict.fromkeys(violations)),
            reason="; ".join(reasons),
            hardware_event_count=0,
            pixel_delta=0.0,
            pre_capture_sha256=None,
            post_capture_sha256=None,
        )

    if len(steps) == 0:
        violations.append("EMPTY_TRAJECTORY")
        reasons.append("trajectory step list is empty")

    valid_step_count = 0
    for idx, step in enumerate(steps):
        if not isinstance(step, Mapping):
            violations.append("INVALID_HARDWARE_EVENT")
            reasons.append(f"step[{idx}] must be a mapping")
            continue

        raw_action = (
            step.get("action")
            or step.get("kind")
            or step.get("type")
            or step.get("event_type")
        )
        raw_backend = (
            step.get("backend")
            or step.get("source")
            or step.get("driver")
            or step.get("method")
        )
        action = str(raw_action).strip().lower() if raw_action is not None else ""
        backend = str(raw_backend).strip().lower() if raw_backend is not None else ""

        action_ok = action in VALID_HARDWARE_ACTIONS
        if not action_ok:
            violations.append("INVALID_HARDWARE_ACTION")
            reasons.append(
                f"step[{idx}] action '{action or '<missing>'}' is not a genuine OS hardware action"
            )

        if not backend:
            backend_ok = False
            violations.append("MISSING_HARDWARE_BACKEND")
            reasons.append(f"step[{idx}] is missing backend/source/driver/method")
        elif backend in BANNED_BACKENDS or backend not in EXTENDED_VALID_HARDWARE_BACKENDS:
            backend_ok = False
            violations.append("INVALID_HARDWARE_BACKEND")
            reasons.append(
                f"step[{idx}] backend '{backend}' is not a genuine OS hardware backend"
            )
        else:
            backend_ok = True

        if action_ok and backend_ok:
            valid_step_count += 1

    if violations:
        return InputPurityVerdict(
            ok=False,
            exit_code=INPUT_PURITY_EXIT_CODE,
            violations=tuple(dict.fromkeys(violations)),
            reason="; ".join(reasons),
            hardware_event_count=valid_step_count,
            pixel_delta=0.0,
            pre_capture_sha256=None,
            post_capture_sha256=None,
        )

    return InputPurityVerdict(
        ok=True,
        exit_code=0,
        violations=(),
        reason="verified genuine OS hardware-input trajectory",
        hardware_event_count=valid_step_count,
        pixel_delta=0.0,
        pre_capture_sha256=None,
        post_capture_sha256=None,
    )


def _pack_signing_payload(pack: Mapping[str, Any]) -> dict[str, Any]:
    """Extract the canonical unsigned portion of a skill pack for digesting."""
    return {
        "schema_version": pack.get("schema_version"),
        "pack_id": pack.get("pack_id"),
        "name": pack.get("name"),
        "target_app": pack.get("target_app"),
        "manifest": pack.get("manifest"),
        "trajectory": pack.get("trajectory"),
        "deopt_policy": pack.get("deopt_policy"),
        "metadata": pack.get("metadata"),
    }


def compile_skill_pack(
    trajectory: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    pack_id: str | None = None,
    name: str | None = None,
    target_app: str | None = None,
    deopt_policy: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    signing_key: str = DEFAULT_SIGNING_KEY,
) -> dict[str, Any]:
    """Compile a verified hardware-input trajectory into a signed skill pack.

    Fail-closed:
    - Raises ``SkillPackPurityError`` (exit 3) on any Canon Law 1 violation.
    - Raises ``SkillPackCompileError`` (exit 1) if ``deopt_policy`` is missing
      or invalid.
    """
    resolved_deopt = deopt_policy
    if resolved_deopt is None and isinstance(trajectory, Mapping):
        resolved_deopt = trajectory.get("deopt_policy")

    deopt_ok, deopt_violations, deopt_reasons = validate_deopt_policy(resolved_deopt)
    if not deopt_ok:
        raise SkillPackCompileError(
            "; ".join(deopt_reasons),
            violations=deopt_violations,
            exit_code=1,
        )

    purity_verdict = validate_trajectory_purity(trajectory)
    if not purity_verdict.ok:
        raise SkillPackPurityError(purity_verdict)

    steps = _extract_steps(trajectory) or []
    inferred_name = (
        name
        or (str(trajectory.get("name")) if isinstance(trajectory, Mapping) and trajectory.get("name") else None)
        or (str(trajectory.get("skill_name")) if isinstance(trajectory, Mapping) and trajectory.get("skill_name") else None)
        or "vision-motor-skill"
    )
    inferred_id = (
        pack_id
        or (str(trajectory.get("pack_id")) if isinstance(trajectory, Mapping) and trajectory.get("pack_id") else None)
        or inferred_name
    )
    resolved_pack_id = _sanitize_pack_id(inferred_id)
    resolved_target_app = (
        target_app
        or (str(trajectory.get("target_app")) if isinstance(trajectory, Mapping) and trajectory.get("target_app") else None)
        or "desktop"
    )

    normalized_steps = [dict(step) for step in steps]
    manifest: dict[str, Any] = {
        "id": resolved_pack_id,
        "name": inferred_name,
        "kind": "vision_motor_skill",
        "target_app": resolved_target_app,
        "step_count": len(normalized_steps),
        "deopt_policy": dict(resolved_deopt),  # type: ignore[arg-type]
        "canon_law_1_enforced": True,
    }

    depot_available = is_depot_available()
    ssdepot_verification: dict[str, Any] | None = None
    calls_ssdepot = False
    fallback_mode = "sterile_fallback"

    if depot_available:
        ssdepot_verification = verify_manifest_certificate(manifest)
        calls_ssdepot = bool(ssdepot_verification.get("calls_ssdepot", False))
        if calls_ssdepot:
            fallback_mode = "ssdepot_v040"

    unsigned_pack: dict[str, Any] = {
        "schema_version": SKILL_PACK_SCHEMA_VERSION,
        "pack_id": resolved_pack_id,
        "name": inferred_name,
        "target_app": resolved_target_app,
        "manifest": manifest,
        "trajectory": {
            "steps": normalized_steps,
            "step_count": len(normalized_steps),
        },
        "deopt_policy": dict(resolved_deopt),  # type: ignore[arg-type]
        "metadata": dict(metadata) if isinstance(metadata, Mapping) else {},
    }

    digest_sha256 = _compute_digest(unsigned_pack)
    signature = _compute_signature(digest_sha256, signing_key)
    compiled_utc = datetime.now(timezone.utc).isoformat()

    certificate: dict[str, Any] = {
        "schema_version": CERTIFICATE_SCHEMA_VERSION,
        "pack_id": resolved_pack_id,
        "manifest_digest_sha256": digest_sha256,
        "signature_algorithm": "hmac-sha256",
        "signature": signature,
        "verified": True,
        "verdict": "ALIGNED",
        "compiled_utc": compiled_utc,
        "canon_law_1_purity": {
            "verified": True,
            "hardware_step_count": purity_verdict.hardware_event_count,
            "shortcut_bypass_detected": False,
        },
        "deopt_policy_present": True,
        "calls_ssdepot": calls_ssdepot,
        "fallback_mode": fallback_mode,
    }
    if ssdepot_verification is not None:
        certificate["ssdepot_certificate"] = ssdepot_verification.get("certificate")

    pack = dict(unsigned_pack)
    pack["certificate"] = certificate
    return pack


def verify_skill_pack(
    pack: Mapping[str, Any],
    *,
    signing_key: str = DEFAULT_SIGNING_KEY,
) -> SkillPackVerificationResult:
    """Verify digest, signature, ``deopt_policy``, and Canon Law 1 purity of a pack."""
    if not isinstance(pack, Mapping):
        return SkillPackVerificationResult(
            ok=False,
            exit_code=1,
            pack_id="",
            digest_valid=False,
            signature_valid=False,
            purity_valid=False,
            deopt_policy_valid=False,
            calls_ssdepot=False,
            fallback_mode="sterile_fallback",
            violations=("MALFORMED_PACK",),
            reasons=("skill pack must be a mapping",),
        )

    pack_id = str(pack.get("pack_id") or "")
    violations: list[str] = []
    reasons: list[str] = []

    deopt_ok, deopt_violations, deopt_reasons = validate_deopt_policy(pack.get("deopt_policy"))
    if not deopt_ok:
        violations.extend(deopt_violations)
        reasons.extend(deopt_reasons)

    trajectory = pack.get("trajectory")
    purity_verdict = (
        validate_trajectory_purity(trajectory)
        if isinstance(trajectory, (Mapping, Sequence)) and not isinstance(trajectory, (str, bytes))
        else validate_trajectory_purity({})
    )
    purity_ok = purity_verdict.ok
    if not purity_ok:
        violations.extend(purity_verdict.violations)
        reasons.append(purity_verdict.reason)

    cert = pack.get("certificate")
    digest_ok = False
    signature_ok = False
    if not isinstance(cert, Mapping):
        violations.append("MISSING_CERTIFICATE")
        reasons.append("skill pack is missing StaticProofCertificateV1 certificate")
    else:
        if cert.get("schema_version") != CERTIFICATE_SCHEMA_VERSION:
            violations.append("INVALID_CERTIFICATE_SCHEMA")
            reasons.append(
                f"certificate.schema_version must be '{CERTIFICATE_SCHEMA_VERSION}'"
            )
        expected_digest = _compute_digest(_pack_signing_payload(pack))
        declared_digest = cert.get("manifest_digest_sha256")
        if isinstance(declared_digest, str) and hmac.compare_digest(declared_digest, expected_digest):
            digest_ok = True
        else:
            violations.append("DIGEST_MISMATCH")
            reasons.append("manifest_digest_sha256 does not match canonical pack payload")

        expected_sig = _compute_signature(expected_digest, signing_key)
        declared_sig = cert.get("signature")
        if isinstance(declared_sig, str) and hmac.compare_digest(declared_sig, expected_sig):
            signature_ok = True
        else:
            violations.append("SIGNATURE_MISMATCH")
            reasons.append("certificate HMAC-SHA256 signature verification failed")

    calls_ssdepot = False
    fallback_mode = "sterile_fallback"
    if is_depot_available() and isinstance(pack.get("manifest"), Mapping):
        ss_res = verify_manifest_certificate(pack["manifest"])
        calls_ssdepot = bool(ss_res.get("calls_ssdepot", False))
        if calls_ssdepot:
            fallback_mode = "ssdepot_v040"

    ok = deopt_ok and purity_ok and digest_ok and signature_ok and len(violations) == 0
    if ok:
        exit_code = 0
    elif not purity_ok:
        exit_code = INPUT_PURITY_EXIT_CODE
    else:
        exit_code = 1

    return SkillPackVerificationResult(
        ok=ok,
        exit_code=exit_code,
        pack_id=pack_id,
        digest_valid=digest_ok,
        signature_valid=signature_ok,
        purity_valid=purity_ok,
        deopt_policy_valid=deopt_ok,
        calls_ssdepot=calls_ssdepot,
        fallback_mode=fallback_mode,
        violations=tuple(dict.fromkeys(violations)),
        reasons=tuple(reasons),
    )


def publish_skill_pack(
    pack: Mapping[str, Any],
    depot_dir: Path | str,
    *,
    signing_key: str = DEFAULT_SIGNING_KEY,
) -> SkillPackPublishResult:
    """Verify and publish a compiled skill pack into a local/cross-repo depot directory."""
    verification = verify_skill_pack(pack, signing_key=signing_key)
    if not verification.ok:
        if not verification.purity_valid:
            verdict = InputPurityVerdict(
                ok=False,
                exit_code=INPUT_PURITY_EXIT_CODE,
                violations=verification.violations,
                reason="; ".join(verification.reasons),
                hardware_event_count=0,
                pixel_delta=0.0,
                pre_capture_sha256=None,
                post_capture_sha256=None,
            )
            raise SkillPackPurityError(verdict)
        raise SkillPackCompileError(
            "; ".join(verification.reasons),
            violations=verification.violations,
            exit_code=verification.exit_code,
        )

    depot_root = Path(depot_dir)
    pack_id = _sanitize_pack_id(str(pack.get("pack_id") or "unnamed-skill-pack"))
    pack_dir = depot_root / pack_id
    pack_dir.mkdir(parents=True, exist_ok=True)
    pack_path = pack_dir / "pack.json"
    pack_path.write_text(json.dumps(dict(pack), indent=2, sort_keys=True) + "\n", encoding="utf-8")

    index_path = depot_root / "index.json"
    index_data: dict[str, Any] = {"schema_version": "skill_pack_depot_index.v1", "packs": {}}
    if index_path.is_file():
        try:
            loaded = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(loaded, Mapping) and isinstance(loaded.get("packs"), Mapping):
                index_data = {
                    "schema_version": str(loaded.get("schema_version") or "skill_pack_depot_index.v1"),
                    "packs": dict(loaded["packs"]),
                }
        except (OSError, json.JSONDecodeError):
            pass

    cert = pack.get("certificate", {})
    digest_sha256 = str(cert.get("manifest_digest_sha256") or "")
    index_data["packs"][pack_id] = {
        "pack_id": pack_id,
        "name": str(pack.get("name") or pack_id),
        "target_app": str(pack.get("target_app") or "desktop"),
        "pack_path": str(pack_path),
        "manifest_digest_sha256": digest_sha256,
        "published_utc": datetime.now(timezone.utc).isoformat(),
    }
    index_path.write_text(json.dumps(index_data, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    calls_ssdepot = False
    fallback_mode = "sterile_fallback"
    if is_depot_available():
        registry = create_pack_registry(roots=[depot_root], include_defaults=False)
        depot = create_depot(registry=registry, roots=[depot_root], verify=False)
        if registry is not None or depot is not None:
            calls_ssdepot = True
            fallback_mode = "ssdepot_v040"

    return SkillPackPublishResult(
        ok=True,
        pack_id=pack_id,
        pack_path=str(pack_path),
        depot_dir=str(depot_root),
        digest_sha256=digest_sha256,
        calls_ssdepot=calls_ssdepot,
        fallback_mode=fallback_mode,
    )


def load_skill_pack(target: Path | str) -> dict[str, Any]:
    """Load a skill pack JSON from a file path or a pack directory containing ``pack.json``."""
    path = Path(target)
    if path.is_dir():
        path = path / "pack.json"
    if not path.is_file():
        raise SkillPackCompileError(
            f"skill pack not found: '{path}'",
            violations=("PACK_NOT_FOUND",),
            exit_code=1,
        )
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SkillPackCompileError(
            f"failed to load skill pack '{path}': {exc}",
            violations=("MALFORMED_PACK",),
            exit_code=1,
        ) from exc
    if not isinstance(parsed, Mapping):
        raise SkillPackCompileError(
            f"skill pack '{path}' must contain a JSON object",
            violations=("MALFORMED_PACK",),
            exit_code=1,
        )
    return dict(parsed)


def inspect_skill_pack(
    target: Mapping[str, Any] | Path | str,
    *,
    signing_key: str = DEFAULT_SIGNING_KEY,
) -> dict[str, Any]:
    """Inspect a compiled skill pack (dict, file path, or pack directory)."""
    pack = dict(target) if isinstance(target, Mapping) else load_skill_pack(target)
    verification = verify_skill_pack(pack, signing_key=signing_key)
    trajectory = pack.get("trajectory")
    steps = _extract_steps(trajectory) if isinstance(trajectory, (Mapping, Sequence)) else []
    cert = pack.get("certificate") if isinstance(pack.get("certificate"), Mapping) else {}
    return {
        "pack_id": str(pack.get("pack_id") or ""),
        "name": str(pack.get("name") or ""),
        "target_app": str(pack.get("target_app") or ""),
        "schema_version": str(pack.get("schema_version") or ""),
        "step_count": len(steps or ()),
        "deopt_policy": pack.get("deopt_policy"),
        "certificate": dict(cert),
        "verification": verification.to_dict(),
        "calls_ssdepot": verification.calls_ssdepot,
        "fallback_mode": verification.fallback_mode,
    }


__all__ = [
    "CERTIFICATE_SCHEMA_VERSION",
    "DEFAULT_SIGNING_KEY",
    "INPUT_PURITY_EXIT_CODE",
    "SKILL_PACK_SCHEMA_VERSION",
    "SkillPackCompileError",
    "SkillPackPublishResult",
    "SkillPackPurityError",
    "SkillPackVerificationResult",
    "compile_skill_pack",
    "inspect_skill_pack",
    "load_skill_pack",
    "publish_skill_pack",
    "validate_deopt_policy",
    "validate_trajectory_purity",
    "verify_skill_pack",
]
