"""Shadow-Verified SmartScript Self-Healing Recompiler (ZM-2).

Synthesizes repaired ``smartscript.v2`` step/manifest candidates from a drifted
``PackDriftReport`` and ``SmartScriptManifest``, stages them in isolation,
runs shadow verification (schema, SHA-256 integrity, exit code, and optional
fixture parity checks), and promotes only verified candidates while failing
closed on any error or mismatch so the last known-good active pack is never
overwritten.

Zero fake LLM calls: deterministic normalization runs locally, and optional
S1/S2 escalation is exposed solely through an explicit ``repair_synthesizer``
callable with honest provenance tracking.

Pure Python 3.10+ stdlib + internal ``fractalpus`` imports.
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.smartscripts._primitives import _utc_now_iso
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    _atomic_write_text,
    _sha256_hex,
    generate_script_source,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "DEFAULT_COMPILER_ABI",
    "DEFAULT_SCHEMA_VERSION",
    "PROVENANCE_DRY_RUN",
    "PROVENANCE_LIVE",
    "PROVENANCE_SYNTHETIC",
    "SUPPORTED_SMARTSCRIPT_V2_SCHEMAS",
    "VALID_PROVENANCES",
    "RepairSynthesisResult",
    "SelfHealOutcome",
    "StepRepairCandidate",
    "self_heal_drifted_pack",
    "synthesize_repair_candidate",
    "verify_repair_candidate",
]

PROVENANCE_LIVE = "live_execution"
PROVENANCE_DRY_RUN = "dry_run"
PROVENANCE_SYNTHETIC = "synthetic_test"

VALID_PROVENANCES: frozenset[str] = frozenset(
    {PROVENANCE_LIVE, PROVENANCE_DRY_RUN, PROVENANCE_SYNTHETIC}
)
SUPPORTED_SMARTSCRIPT_V2_SCHEMAS: frozenset[str] = frozenset(
    {"2.0", "2.1", "smartscript.v2", "smartscripts.v2"}
)
DEFAULT_SCHEMA_VERSION = "2.1"
DEFAULT_COMPILER_ABI = "smartscripts.v2"

FixtureCheck = Callable[[Path, SmartScriptManifest, dict[str, Any]], Any]
RepairSynthesizer = Callable[[Any, SmartScriptManifest], Any]


@dataclass(frozen=True)
class StepRepairCandidate:
    """Single synthesized repair delta for a SmartScript step."""

    step_index: int
    original_step: dict[str, Any]
    repaired_step: dict[str, Any]
    repair_kind: str
    reason: str
    provenance: str = PROVENANCE_LIVE

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "original_step": copy.deepcopy(self.original_step),
            "repaired_step": copy.deepcopy(self.repaired_step),
            "repair_kind": self.repair_kind,
            "reason": self.reason,
            "provenance": self.provenance,
        }


@dataclass(frozen=True)
class RepairSynthesisResult:
    """Outcome of synthesizing a repaired candidate manifest from drift."""

    skill_id: str
    candidate_manifest: SmartScriptManifest | None
    step_repairs: list[StepRepairCandidate] = field(default_factory=list)
    schema_normalized: bool = False
    synthesized: bool = False
    provenance: str = PROVENANCE_LIVE
    error: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "candidate_version": (
                int(self.candidate_manifest.version)
                if self.candidate_manifest is not None
                else None
            ),
            "step_repairs": [r.to_dict() for r in self.step_repairs],
            "schema_normalized": bool(self.schema_normalized),
            "synthesized": bool(self.synthesized),
            "provenance": self.provenance,
            "error": self.error,
            "details": copy.deepcopy(self.details),
        }


@dataclass(frozen=True)
class SelfHealOutcome:
    """Structured result of synthesize -> stage -> shadow verify -> promote."""

    skill_id: str
    drift_kinds: list[str]
    synthesis: RepairSynthesisResult
    candidate_version: int | None = None
    candidate_sha256: str = ""
    script_sha256: str = ""
    shadow_passed: bool = False
    promoted: bool = False
    rejected_fail_closed: bool = False
    rolled_back: bool = False
    dry_run: bool = False
    provenance: str = PROVENANCE_LIVE
    mismatches: list[str] = field(default_factory=list)
    error: str = ""
    exit_code: int | None = None
    expected_exit_code: int = 0
    preserved_last_known_good: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "drift_kinds": list(self.drift_kinds),
            "synthesis": self.synthesis.to_dict(),
            "candidate_version": self.candidate_version,
            "candidate_sha256": self.candidate_sha256,
            "script_sha256": self.script_sha256,
            "shadow_passed": bool(self.shadow_passed),
            "promoted": bool(self.promoted),
            "rejected_fail_closed": bool(self.rejected_fail_closed),
            "rolled_back": bool(self.rolled_back),
            "dry_run": bool(self.dry_run),
            "provenance": self.provenance,
            "mismatches": list(self.mismatches),
            "error": self.error,
            "exit_code": self.exit_code,
            "expected_exit_code": self.expected_exit_code,
            "preserved_last_known_good": bool(self.preserved_last_known_good),
        }


def _tail_text(value: Any, *, limit: int = 1000) -> str:
    if value is None:
        return ""
    text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)
    text = text.strip()
    return text if len(text) <= limit else text[-limit:]


def _diff_steps(
    original_steps: Sequence[SmartScriptStep],
    repaired_steps: Sequence[SmartScriptStep],
    *,
    repair_kind: str,
    reason: str,
    provenance: str,
) -> list[StepRepairCandidate]:
    orig_by_idx = {int(s.step_index): s.to_dict() for s in original_steps}
    repairs: list[StepRepairCandidate] = []
    for step in repaired_steps:
        idx = int(step.step_index)
        new_dict = step.to_dict()
        old_dict = orig_by_idx.get(idx, {})
        if new_dict != old_dict:
            repairs.append(
                StepRepairCandidate(
                    step_index=idx,
                    original_step=old_dict,
                    repaired_step=new_dict,
                    repair_kind=repair_kind,
                    reason=reason,
                    provenance=provenance,
                )
            )
    return repairs


def _normalize_runner_result(
    raw: Any,
    *,
    default_expected_exit: int = 0,
) -> tuple[int | None, str, dict[str, Any]]:
    details: dict[str, Any] = {}
    if isinstance(raw, bool):
        return (default_expected_exit if raw else 1), ("ok" if raw else "runner returned False"), details
    if type(raw) is int:
        return raw, "", details
    if isinstance(raw, tuple) and len(raw) >= 1 and type(raw[0]) is int:
        detail = str(raw[1]) if len(raw) >= 2 else ""
        return raw[0], detail, details
    if isinstance(raw, dict):
        details.update(raw)
        code = raw.get("exit_code")
        if type(code) is int:
            return code, str(raw.get("detail") or raw.get("stderr") or raw.get("error") or ""), details
        if raw.get("passed") is True:
            return default_expected_exit, "", details
        return 1, str(raw.get("error") or "runner reported failure"), details
    return 1, f"unexpected shadow_runner return type: {type(raw).__name__}", details


def synthesize_repair_candidate(
    drift_report: Any,
    manifest: SmartScriptManifest,
    *,
    repair_synthesizer: RepairSynthesizer | None = None,
    target_version: int | None = None,
    heal_reason: str = "self_healing_recompile",
    provenance: str = PROVENANCE_LIVE,
) -> RepairSynthesisResult:
    """Synthesize a repaired ``smartscript.v2`` candidate manifest from drift.

    Performs deterministic schema/version normalization without mutating the
    input ``manifest``. When ``repair_synthesizer`` is supplied (e.g. an S1/S2
    escalation hook), invokes it and strictly validates the returned manifest.
    Fails closed on any validation or synthesizer error.
    """
    if provenance not in VALID_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; expected one of {sorted(VALID_PROVENANCES)}"
        )
    if target_version is not None and (
        isinstance(target_version, bool) or not isinstance(target_version, int) or target_version < 1
    ):
        raise ValueError(
            f"target_version must be a positive int >= 1, got {target_version!r}"
        )

    skill_id = str(getattr(drift_report, "skill_id", "") or manifest.skill_id or "")
    original_steps = list(manifest.steps)
    candidate = copy.deepcopy(manifest)

    old_version = int(manifest.version)
    new_version = int(target_version) if target_version is not None else old_version + 1
    candidate.version = new_version
    candidate.parent_version = old_version

    schema_normalized = False
    if candidate.schema_version != DEFAULT_SCHEMA_VERSION:
        candidate.schema_version = DEFAULT_SCHEMA_VERSION
        schema_normalized = True
    if candidate.manifest_schema_version != DEFAULT_SCHEMA_VERSION:
        candidate.manifest_schema_version = DEFAULT_SCHEMA_VERSION
        schema_normalized = True
    if candidate.compiler_abi != DEFAULT_COMPILER_ABI:
        candidate.compiler_abi = DEFAULT_COMPILER_ABI
        schema_normalized = True

    candidate.heal_reason = heal_reason
    candidate.provenance = provenance
    candidate.compiled_at_utc = _utc_now_iso()
    candidate.degraded = False
    candidate.consecutive_failures = 0
    candidate.rollback_disabled = False
    candidate.enabled = True

    step_repairs: list[StepRepairCandidate] = []
    details: dict[str, Any] = {
        "source_version": old_version,
        "target_version": new_version,
        "drift_kinds": list(getattr(drift_report, "drift_kinds", []) or []),
        "synthesizer_invoked": repair_synthesizer is not None,
    }

    if repair_synthesizer is not None:
        try:
            raw_repair = repair_synthesizer(drift_report, candidate)
        except Exception as exc:  # noqa: BLE001
            return RepairSynthesisResult(
                skill_id=skill_id,
                candidate_manifest=None,
                step_repairs=[],
                schema_normalized=schema_normalized,
                synthesized=False,
                provenance=provenance,
                error=f"repair_synthesizer_error: {exc}",
                details=details,
            )

        if isinstance(raw_repair, RepairSynthesisResult):
            if not raw_repair.synthesized or raw_repair.candidate_manifest is None:
                return raw_repair
            candidate = copy.deepcopy(raw_repair.candidate_manifest)
            step_repairs.extend(raw_repair.step_repairs)
        elif isinstance(raw_repair, SmartScriptManifest):
            candidate = copy.deepcopy(raw_repair)
        elif isinstance(raw_repair, dict):
            try:
                candidate = SmartScriptManifest.from_dict(raw_repair)
            except Exception as exc:  # noqa: BLE001
                return RepairSynthesisResult(
                    skill_id=skill_id,
                    candidate_manifest=None,
                    step_repairs=[],
                    schema_normalized=schema_normalized,
                    synthesized=False,
                    provenance=provenance,
                    error=f"invalid_synthesized_manifest: {exc}",
                    details=details,
                )
        elif raw_repair is None:
            return RepairSynthesisResult(
                skill_id=skill_id,
                candidate_manifest=None,
                step_repairs=[],
                schema_normalized=schema_normalized,
                synthesized=False,
                provenance=provenance,
                error="repair_synthesizer returned None",
                details=details,
            )
        else:
            return RepairSynthesisResult(
                skill_id=skill_id,
                candidate_manifest=None,
                step_repairs=[],
                schema_normalized=schema_normalized,
                synthesized=False,
                provenance=provenance,
                error=f"unsupported_repair_synthesizer_return_type: {type(raw_repair).__name__}",
                details=details,
            )

        if not step_repairs:
            step_repairs = _diff_steps(
                original_steps,
                candidate.steps,
                repair_kind="synthesizer_repair",
                reason=heal_reason,
                provenance=provenance,
            )

    if candidate.schema_version not in SUPPORTED_SMARTSCRIPT_V2_SCHEMAS:
        return RepairSynthesisResult(
            skill_id=skill_id,
            candidate_manifest=None,
            step_repairs=step_repairs,
            schema_normalized=schema_normalized,
            synthesized=False,
            provenance=provenance,
            error=f"unsupported_schema_version: {candidate.schema_version!r}",
            details=details,
        )

    return RepairSynthesisResult(
        skill_id=skill_id,
        candidate_manifest=candidate,
        step_repairs=step_repairs,
        schema_normalized=schema_normalized,
        synthesized=True,
        provenance=provenance,
        details=details,
    )


def verify_repair_candidate(
    script_path: Path | str,
    manifest: SmartScriptManifest,
    *,
    expected_script_sha256: str | None = None,
    expected_exit_code: int = 0,
    fixture_checks: Sequence[FixtureCheck] | None = None,
    shadow_runner: Callable[[Path, SmartScriptManifest], Any] | None = None,
    timeout_s: float = 30.0,
) -> tuple[bool, list[str], int | None, dict[str, Any]]:
    """Shadow-verify a staged repair candidate before any promotion.

    Validates schema version, script existence (non-symlink), SHA-256 digest
    integrity, execution exit code parity, and any caller-supplied fixture
    checks. Fails closed on every error or mismatch.
    """
    mismatches: list[str] = []
    details: dict[str, Any] = {}
    path = Path(script_path)

    if manifest.schema_version not in SUPPORTED_SMARTSCRIPT_V2_SCHEMAS:
        mismatches.append(f"unsupported_schema_version: {manifest.schema_version!r}")

    if path.is_symlink() or not path.is_file():
        mismatches.append(f"candidate_script_missing_or_symlink: {path.name}")
        return False, mismatches, None, details

    try:
        actual_source = path.read_text(encoding="utf-8")
        actual_sha = _sha256_hex(actual_source)
    except (OSError, UnicodeDecodeError) as exc:
        mismatches.append(f"candidate_script_read_failed: {exc}")
        return False, mismatches, None, details

    details["actual_script_sha256"] = actual_sha
    if expected_script_sha256 and actual_sha != expected_script_sha256:
        mismatches.append(
            f"script_sha256_mismatch: expected {expected_script_sha256}, got {actual_sha}"
        )

    sha_ok, sha_msg = manifest.verify_integrity(script_path=path)
    details["sha256_verified"] = bool(sha_ok)
    if not sha_ok:
        mismatches.append(f"sha_integrity_failed: {sha_msg}")

    exit_code: int | None = None
    if shadow_runner is not None:
        try:
            raw_res = shadow_runner(path, manifest)
            exit_code, runner_detail, runner_meta = _normalize_runner_result(
                raw_res, default_expected_exit=expected_exit_code
            )
            if runner_detail:
                details["runner_detail"] = runner_detail
            if runner_meta:
                details.update(runner_meta)
        except Exception as exc:  # noqa: BLE001
            mismatches.append(f"shadow_runner_error: {exc}")
    else:
        try:
            proc = subprocess.run(
                [sys.executable, str(path)],
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                **windows_silent_subprocess_kwargs(),
            )
            exit_code = int(proc.returncode)
            if proc.stdout:
                details["stdout_tail"] = _tail_text(proc.stdout)
            if proc.stderr:
                details["stderr_tail"] = _tail_text(proc.stderr)
        except subprocess.TimeoutExpired as exc:
            details["timed_out"] = True
            out_tail = _tail_text(exc.stdout)
            err_tail = _tail_text(exc.stderr)
            if out_tail:
                details["stdout_tail"] = out_tail
            if err_tail:
                details["stderr_tail"] = err_tail
            mismatches.append(f"subprocess_timeout: exceeded {timeout_s}s")
        except Exception as exc:  # noqa: BLE001
            mismatches.append(f"subprocess_error: {exc}")

    if exit_code is not None and exit_code != expected_exit_code:
        mismatches.append(
            f"exit_code_mismatch: expected {expected_exit_code}, got {exit_code}"
        )

    if fixture_checks:
        for idx, check in enumerate(fixture_checks):
            try:
                res = check(path, manifest, details)
            except Exception as exc:  # noqa: BLE001
                mismatches.append(f"fixture_check_{idx}_error: {exc}")
                continue
            if isinstance(res, tuple) and len(res) >= 1 and isinstance(res[0], bool):
                ok = res[0]
                msg = str(res[1]) if len(res) >= 2 else ""
                if not ok:
                    mismatches.append(f"fixture_check_{idx}_failed: {msg or 'mismatch'}")
            elif res is False:
                mismatches.append(f"fixture_check_{idx}_failed: returned False")

    passed = len(mismatches) == 0 and bool(sha_ok)
    return passed, mismatches, exit_code, details


def self_heal_drifted_pack(
    store_dir: Path | str,
    skill_id: str,
    *,
    drift_report: Any | None = None,
    repair_synthesizer: RepairSynthesizer | None = None,
    shadow_runner: Callable[[Path, SmartScriptManifest], Any] | None = None,
    fixture_checks: Sequence[FixtureCheck] | None = None,
    expected_exit_code: int = 0,
    timeout_s: float = 30.0,
    dry_run: bool = False,
    provenance: str = PROVENANCE_LIVE,
    repo_root: Path | str | None = None,
) -> SelfHealOutcome:
    """Orchestrate repair synthesis -> staging -> shadow verify -> atomic promotion.

    Fails closed at every stage so the last known-good active script and
    manifest are preserved untouched whenever synthesis, integrity, or shadow
    verification fails.
    """
    from fractalpus.smartscripts.drift_recompiler import (
        CandidatePack,
        _promote_candidate_with_rollback,
        _read_json_dict,
        _resolve_active_pack_paths,
        detect_pack_drift,
    )

    if provenance not in VALID_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; expected one of {sorted(VALID_PROVENANCES)}"
        )

    resolved_store = Path(store_dir)
    skill_dir = resolved_store / skill_id
    report = drift_report or detect_pack_drift(
        skill_dir,
        repo_root=repo_root,
        check_exit_code=False,
        shadow_runner=shadow_runner,
        expected_exit_code=expected_exit_code,
        timeout_s=timeout_s,
    )
    drift_kinds = list(getattr(report, "drift_kinds", []) or [])

    _active, active_version, manifest_path, _script_path, resolve_err = (
        _resolve_active_pack_paths(skill_dir)
    )
    if resolve_err or manifest_path is None:
        err = resolve_err or f"no manifest found in {skill_dir}"
        empty_synth = RepairSynthesisResult(
            skill_id=skill_id,
            candidate_manifest=None,
            synthesized=False,
            provenance=provenance,
            error=err,
        )
        return SelfHealOutcome(
            skill_id=skill_id,
            drift_kinds=drift_kinds,
            synthesis=empty_synth,
            rejected_fail_closed=True,
            dry_run=dry_run,
            provenance=provenance,
            mismatches=[f"manifest_load_failed: {err}"],
            error=err,
            expected_exit_code=expected_exit_code,
            preserved_last_known_good=True,
        )

    manifest_raw, read_err = _read_json_dict(manifest_path)
    if manifest_raw is None:
        err = f"failed to read manifest {manifest_path.name}: {read_err}"
        empty_synth = RepairSynthesisResult(
            skill_id=skill_id,
            candidate_manifest=None,
            synthesized=False,
            provenance=provenance,
            error=err,
        )
        return SelfHealOutcome(
            skill_id=skill_id,
            drift_kinds=drift_kinds,
            synthesis=empty_synth,
            rejected_fail_closed=True,
            dry_run=dry_run,
            provenance=provenance,
            mismatches=[f"manifest_read_failed: {err}"],
            error=err,
            expected_exit_code=expected_exit_code,
            preserved_last_known_good=True,
        )

    base_manifest = SmartScriptManifest.from_dict(manifest_raw)
    next_version = max(int(base_manifest.version), active_version or int(base_manifest.version)) + 1

    synthesis = synthesize_repair_candidate(
        report,
        base_manifest,
        repair_synthesizer=repair_synthesizer,
        target_version=next_version,
        heal_reason="self_healing_recompile",
        provenance=provenance,
    )
    if not synthesis.synthesized or synthesis.candidate_manifest is None:
        err = synthesis.error or "repair synthesis failed"
        return SelfHealOutcome(
            skill_id=skill_id,
            drift_kinds=drift_kinds,
            synthesis=synthesis,
            rejected_fail_closed=True,
            dry_run=dry_run,
            provenance=provenance,
            mismatches=[err],
            error=err,
            expected_exit_code=expected_exit_code,
            preserved_last_known_good=True,
        )

    candidate_manifest = synthesis.candidate_manifest
    with tempfile.TemporaryDirectory(prefix=f"fractalpus-selfheal-{skill_id}-") as tmp_dir:
        stage = Path(tmp_dir)
        script_filename = f"v{candidate_manifest.version}.py"
        manifest_filename = f"v{candidate_manifest.version}.manifest.json"
        candidate_manifest.script_filename = script_filename

        source = generate_script_source(candidate_manifest, store_dir=resolved_store)
        script_out = stage / script_filename
        _atomic_write_text(script_out, source)

        script_sha256 = _sha256_hex(source)
        candidate_manifest.script_sha256 = script_sha256
        manifest_sha256 = candidate_manifest.compute_sha256()
        candidate_manifest.manifest_sha256 = manifest_sha256

        manifest_out = stage / manifest_filename
        _atomic_write_text(
            manifest_out,
            json.dumps(candidate_manifest.to_dict(), indent=2, sort_keys=True) + "\n",
        )

        passed, mismatches, exit_code, _details = verify_repair_candidate(
            script_out,
            candidate_manifest,
            expected_script_sha256=script_sha256,
            expected_exit_code=expected_exit_code,
            fixture_checks=fixture_checks,
            shadow_runner=shadow_runner,
            timeout_s=timeout_s,
        )

        if not passed:
            err = "; ".join(mismatches) or "shadow verification failed"
            return SelfHealOutcome(
                skill_id=skill_id,
                drift_kinds=drift_kinds,
                synthesis=synthesis,
                candidate_version=int(candidate_manifest.version),
                candidate_sha256=manifest_sha256,
                script_sha256=script_sha256,
                shadow_passed=False,
                promoted=False,
                rejected_fail_closed=True,
                dry_run=dry_run,
                provenance=provenance,
                mismatches=mismatches,
                error=err,
                exit_code=exit_code,
                expected_exit_code=expected_exit_code,
                preserved_last_known_good=True,
            )

        if dry_run:
            return SelfHealOutcome(
                skill_id=skill_id,
                drift_kinds=drift_kinds,
                synthesis=synthesis,
                candidate_version=int(candidate_manifest.version),
                candidate_sha256=manifest_sha256,
                script_sha256=script_sha256,
                shadow_passed=True,
                promoted=False,
                rejected_fail_closed=False,
                dry_run=True,
                provenance=provenance,
                exit_code=exit_code,
                expected_exit_code=expected_exit_code,
                preserved_last_known_good=True,
            )

        candidate_pack = CandidatePack(
            skill_id=candidate_manifest.skill_id,
            version=int(candidate_manifest.version),
            staging_dir=stage,
            manifest_path=manifest_out,
            script_path=script_out,
            manifest=candidate_manifest,
            script_sha256=script_sha256,
            manifest_sha256=manifest_sha256,
            source_dir=skill_dir,
        )
        promoted, rolled_back, swap_err, _backup = _promote_candidate_with_rollback(
            skill_dir, candidate_pack
        )
        return SelfHealOutcome(
            skill_id=skill_id,
            drift_kinds=drift_kinds,
            synthesis=synthesis,
            candidate_version=int(candidate_manifest.version),
            candidate_sha256=manifest_sha256,
            script_sha256=script_sha256,
            shadow_passed=True,
            promoted=promoted,
            rejected_fail_closed=not promoted,
            rolled_back=rolled_back,
            dry_run=False,
            provenance=provenance,
            mismatches=[swap_err] if swap_err else [],
            error=swap_err,
            exit_code=exit_code,
            expected_exit_code=expected_exit_code,
            preserved_last_known_good=True,
        )
