"""Closed-loop SmartScript Self-Healing Crucible (ZS-3 #7877 / #4770).

Proves the end-to-end closed loop inside a sterile temporary directory:
1. Baseline SmartScript v2 pack setup with SHA-256 hashes and ``active.json``.
2. Synthetic drift injection and deterministic classification via ``detect_drift``.
3. Self-healing recompile via ``self_heal_drifted_pack`` (synthesis + staging +
   shadow verification + atomic promotion).
4. Sealed atomic hot-swap cutover via ``execute_atomic_cutover`` and
   ``verify_cutover_seal`` (happy path).
5. Rollback proof via ``execute_atomic_cutover`` with a failing
   ``post_swap_check``, verifying ``status == "rolled_back"``, valid seal, and
   exact preservation of the pre-swap bundle SHA-256.

Pure Python 3.10+ stdlib + internal ``fractalpus`` imports.
"""

from __future__ import annotations

import json
import tempfile
import time
from collections.abc import Mapping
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
from fractalpus.smartscripts.cutover_receipts import (
    compute_bundle_sha256,
    execute_atomic_cutover,
    verify_cutover_seal,
)
from fractalpus.smartscripts.drift_detector import DriftKind, detect_drift
from fractalpus.smartscripts.self_healing_recompiler import (
    PROVENANCE_SYNTHETIC,
    self_heal_drifted_pack,
)

__all__ = [
    "format_self_healing_crucible_report_text",
    "run_smartscript_self_healing_crucible",
]

CRUCIBLE_NAME = "zs3-smartscript-self-healing-crucible"


def _write_pack_bundle(
    target_dir: Path,
    manifest: SmartScriptManifest,
    source: str,
) -> tuple[str, str]:
    """Write script, manifest, and active pointer into ``target_dir``."""
    target_dir.mkdir(parents=True, exist_ok=True)
    script_filename = f"v{manifest.version}.py"
    manifest_filename = f"v{manifest.version}.manifest.json"
    manifest.script_filename = script_filename
    script_sha256 = _sha256_hex(source)
    manifest.script_sha256 = script_sha256
    manifest_sha256 = manifest.compute_sha256()
    manifest.manifest_sha256 = manifest_sha256

    _atomic_write_text(target_dir / script_filename, source)
    _atomic_write_text(
        target_dir / manifest_filename,
        json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n",
    )
    active_payload = {
        "skill_id": manifest.skill_id,
        "version": int(manifest.version),
        "manifest_filename": manifest_filename,
        "script_filename": script_filename,
        "manifest_sha256": manifest_sha256,
        "script_sha256": script_sha256,
    }
    _atomic_write_text(
        target_dir / "active.json",
        json.dumps(active_payload, indent=2, sort_keys=True) + "\n",
    )
    return script_sha256, manifest_sha256


def _build_baseline_manifest(skill_id: str) -> SmartScriptManifest:
    step = SmartScriptStep(
        step_index=0,
        step_kind="action",
        modality="shell",
        action="baseline_check",
        params={"command": "echo baseline-ok"},
        expected_exit_code=0,
    )
    return SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=skill_id,
        version=1,
        schema_version="2.0",
        manifest_schema_version="2.0",
        compiler_abi="smartscripts.v2",
        steps=[step],
        compiled_at_utc=_utc_now_iso(),
        provenance=PROVENANCE_SYNTHETIC,
    )


def _deterministic_shadow_runner(*_args: Any, **_kwargs: Any) -> int:
    """Fast in-process shadow runner returning clean exit code 0."""
    return 0


def run_smartscript_self_healing_crucible(
    skill_id: str = "zs3-self-healing-demo",
) -> dict[str, Any]:
    """Execute the closed-loop SmartScript self-healing crucible.

    Runs inside a sterile ``tempfile.TemporaryDirectory`` and returns a
    JSON-serializable receipt dict detailing every stage and timing.
    """
    t_total_start = time.perf_counter()
    stage_timings_ms: dict[str, float] = {}
    errors: list[str] = []

    drift_section: dict[str, Any] = {}
    recompile_section: dict[str, Any] = {}
    cutover_section: dict[str, Any] = {}
    rollback_section: dict[str, Any] = {}

    with tempfile.TemporaryDirectory(prefix="fractalpus-zs3-crucible-") as tmp_root:
        root = Path(tmp_root)
        store_dir = root / "store"
        skill_dir = store_dir / skill_id
        bundles_dir = root / "bundles"
        live_bundle_dir = bundles_dir / "live"
        healed_staging_dir = bundles_dir / "staging-healed"
        bad_candidate_dir = bundles_dir / "staging-bad"
        receipts_dir = root / "receipts"

        # 1. Setup baseline SmartScript pack + initial live bundle.
        t0 = time.perf_counter()
        baseline_manifest = _build_baseline_manifest(skill_id)
        baseline_source = generate_script_source(baseline_manifest, store_dir=store_dir)
        baseline_script_sha, baseline_manifest_sha = _write_pack_bundle(
            skill_dir, baseline_manifest, baseline_source
        )
        _write_pack_bundle(live_bundle_dir, baseline_manifest, baseline_source)
        stage_timings_ms["setup"] = round((time.perf_counter() - t0) * 1000.0, 3)

        # 2. Inject synthetic drift and classify with detect_drift.
        t0 = time.perf_counter()
        drift_report = detect_drift(
            skill_id,
            expected_selectors={"submit_btn": "#submit-v1"},
            observed_selectors={"submit_btn": "#submit-v2"},
            expected_schema={"version": "2.0", "status": "ok"},
            observed_schema={"version": "2.1", "status": "ok"},
            details={"injected_by": CRUCIBLE_NAME},
        )
        drift_ok = (
            bool(drift_report.drifted)
            and drift_report.primary_kind != DriftKind.NONE
        )
        if not drift_ok:
            errors.append(
                f"drift_detection_failed: drifted={drift_report.drifted} "
                f"primary_kind={drift_report.primary_kind.value}"
            )
        drift_section = {
            "ok": drift_ok,
            "drifted": bool(drift_report.drifted),
            "primary_kind": drift_report.primary_kind.value,
            "severity": drift_report.severity.value,
            "recommended_action": drift_report.recommended_action,
            "finding_count": len(drift_report.findings),
            "baseline_script_sha256": baseline_script_sha,
            "baseline_manifest_sha256": baseline_manifest_sha,
        }
        stage_timings_ms["drift_detection"] = round((time.perf_counter() - t0) * 1000.0, 3)

        # 3. Recompile / heal (happy path).
        t0 = time.perf_counter()
        heal_outcome = self_heal_drifted_pack(
            store_dir,
            skill_id,
            drift_report=drift_report,
            shadow_runner=_deterministic_shadow_runner,
            expected_exit_code=0,
            provenance=PROVENANCE_SYNTHETIC,
        )
        recompile_ok = (
            bool(heal_outcome.shadow_passed)
            and bool(heal_outcome.promoted)
            and not bool(heal_outcome.rejected_fail_closed)
        )
        if not recompile_ok:
            errors.append(f"recompile_failed: {heal_outcome.error or heal_outcome.mismatches}")
        recompile_section = {
            "ok": recompile_ok,
            "candidate_version": heal_outcome.candidate_version,
            "candidate_sha256": heal_outcome.candidate_sha256,
            "script_sha256": heal_outcome.script_sha256,
            "shadow_passed": bool(heal_outcome.shadow_passed),
            "promoted": bool(heal_outcome.promoted),
            "rejected_fail_closed": bool(heal_outcome.rejected_fail_closed),
            "rolled_back": bool(heal_outcome.rolled_back),
            "provenance": heal_outcome.provenance,
            "error": heal_outcome.error,
        }
        stage_timings_ms["recompile"] = round((time.perf_counter() - t0) * 1000.0, 3)

        # 4. Atomic cutover proof (happy path).
        t0 = time.perf_counter()
        healed_manifest_obj = heal_outcome.synthesis.candidate_manifest
        if healed_manifest_obj is None:
            cutover_ok = False
            errors.append("atomic_cutover_skipped: missing healed candidate manifest")
            cutover_section = {"ok": False, "error": "missing healed candidate manifest"}
            healed_bundle_sha = ""
        else:
            healed_source = generate_script_source(healed_manifest_obj, store_dir=store_dir)
            _write_pack_bundle(healed_staging_dir, healed_manifest_obj, healed_source)
            cutover_receipt_path = receipts_dir / "cutover_happy.json"
            cutover_receipt = execute_atomic_cutover(
                skill_id,
                staging_dir=healed_staging_dir,
                target_dir=live_bundle_dir,
                receipt_path=cutover_receipt_path,
                post_swap_check=lambda _p: (True, "post_swap_ok"),
                metadata={"stage": "atomic_cutover", "crucible": CRUCIBLE_NAME},
            )
            seal_ok, seal_reason = verify_cutover_seal(
                cutover_receipt, bundle_dir=live_bundle_dir
            )
            healed_bundle_sha = compute_bundle_sha256(live_bundle_dir)
            cutover_ok = (
                cutover_receipt.status == "cutover_succeeded"
                and not cutover_receipt.rolled_back
                and seal_ok
                and cutover_receipt_path.is_file()
            )
            if not cutover_ok:
                errors.append(
                    f"atomic_cutover_failed: status={cutover_receipt.status} "
                    f"rolled_back={cutover_receipt.rolled_back} seal={seal_reason}"
                )
            cutover_section = {
                "ok": cutover_ok,
                "cutover_id": cutover_receipt.cutover_id,
                "status": cutover_receipt.status,
                "rolled_back": bool(cutover_receipt.rolled_back),
                "seal_valid": bool(seal_ok),
                "seal_reason": seal_reason,
                "previous_sha256": cutover_receipt.previous_sha256,
                "new_sha256": cutover_receipt.new_sha256,
                "live_bundle_sha256": healed_bundle_sha,
            }
        stage_timings_ms["atomic_cutover"] = round((time.perf_counter() - t0) * 1000.0, 3)

        # 5. Rollback proof (simulated post_swap_check failure).
        t0 = time.perf_counter()
        bad_manifest = _build_baseline_manifest(skill_id)
        bad_manifest.version = (heal_outcome.candidate_version or 2) + 1
        bad_manifest.steps[0] = SmartScriptStep(
            step_index=0,
            step_kind="action",
            modality="shell",
            action="bad_candidate_check",
            params={"command": "echo bad-candidate"},
            expected_exit_code=0,
        )
        bad_source = generate_script_source(bad_manifest, store_dir=store_dir)
        _write_pack_bundle(bad_candidate_dir, bad_manifest, bad_source)

        pre_rollback_sha = compute_bundle_sha256(live_bundle_dir)
        rollback_receipt_path = receipts_dir / "cutover_rollback.json"
        rollback_receipt = execute_atomic_cutover(
            skill_id,
            staging_dir=bad_candidate_dir,
            target_dir=live_bundle_dir,
            receipt_path=rollback_receipt_path,
            post_swap_check=lambda _p: (False, "simulated_verification_failure"),
            metadata={"stage": "rollback_proof", "crucible": CRUCIBLE_NAME},
        )
        rb_seal_ok, rb_seal_reason = verify_cutover_seal(
            rollback_receipt, bundle_dir=live_bundle_dir
        )
        post_rollback_sha = compute_bundle_sha256(live_bundle_dir)
        hash_preserved = bool(pre_rollback_sha) and (post_rollback_sha == pre_rollback_sha)
        rollback_ok = (
            rollback_receipt.status == "rolled_back"
            and bool(rollback_receipt.rolled_back)
            and rb_seal_ok
            and hash_preserved
            and rollback_receipt_path.is_file()
        )
        if not rollback_ok:
            errors.append(
                f"rollback_proof_failed: status={rollback_receipt.status} "
                f"rolled_back={rollback_receipt.rolled_back} seal={rb_seal_reason} "
                f"hash_preserved={hash_preserved}"
            )
        rollback_section = {
            "ok": rollback_ok,
            "cutover_id": rollback_receipt.cutover_id,
            "status": rollback_receipt.status,
            "rolled_back": bool(rollback_receipt.rolled_back),
            "reason": rollback_receipt.reason,
            "seal_valid": bool(rb_seal_ok),
            "seal_reason": rb_seal_reason,
            "pre_rollback_sha256": pre_rollback_sha,
            "post_rollback_sha256": post_rollback_sha,
            "hash_preserved": hash_preserved,
        }
        stage_timings_ms["rollback_proof"] = round((time.perf_counter() - t0) * 1000.0, 3)

    total_duration_ms = round((time.perf_counter() - t_total_start) * 1000.0, 3)
    overall_ok = (
        bool(drift_section.get("ok"))
        and bool(recompile_section.get("ok"))
        and bool(cutover_section.get("ok"))
        and bool(rollback_section.get("ok"))
        and len(errors) == 0
    )

    return {
        "ok": overall_ok,
        "crucible": CRUCIBLE_NAME,
        "skill_id": skill_id,
        "drift_detection": drift_section,
        "recompile": recompile_section,
        "atomic_cutover": cutover_section,
        "rollback_proof": rollback_section,
        "stage_timings_ms": stage_timings_ms,
        "total_duration_ms": total_duration_ms,
        "errors": errors,
    }


def format_self_healing_crucible_report_text(receipt: Mapping[str, Any]) -> str:
    """Format a self-healing crucible receipt as concise human-readable text."""
    ok = bool(receipt.get("ok"))
    status = "PASS" if ok else "FAIL"
    drift = receipt.get("drift_detection") or {}
    recompile = receipt.get("recompile") or {}
    cutover = receipt.get("atomic_cutover") or {}
    rollback = receipt.get("rollback_proof") or {}
    duration = receipt.get("total_duration_ms", 0.0)
    errors = receipt.get("errors") or []

    lines = [
        f"SmartScript Self-Healing Crucible: {status}",
        f"  skill_id: {receipt.get('skill_id', '')}",
        f"  drift: kind={drift.get('primary_kind', 'unknown')} drifted={drift.get('drifted')}",
        f"  recompile: promoted={recompile.get('promoted')} version=v{recompile.get('candidate_version')}",
        f"  cutover: status={cutover.get('status')} seal_valid={cutover.get('seal_valid')} ({cutover.get('seal_reason')})",
        f"  rollback: status={rollback.get('status')} seal_valid={rollback.get('seal_valid')} hash_preserved={rollback.get('hash_preserved')}",
        f"  duration_ms: {duration}",
    ]
    if errors:
        lines.append("  errors:")
        for err in errors:
            lines.append(f"    - {err}")
    return "\n".join(lines)
