"""Stage 4 (Zero-Trust Federated Tablets) & Stage 5 (Shadow-Evolution Cycle).

Extracted from ``fractalpus.self_host_dogfood`` (SING-33C).
Zero imports from ``fractalpus.self_host_dogfood``.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sys
import time
from pathlib import Path

from fractalpus.cognitive_profiler import utc_now_iso
from fractalpus.federated_tablets import (
    FederatedBundle,
    FederatedRegistry,
    PublisherKeyring,
    VerificationResult,
    export_bundle,
    scan_bundle_hygiene,
    verify_bundle_integrity,
)
from fractalpus.rsi.lineage import (
    EvaluationReceipt,
    NegativeResultLedger,
    PairedTaskOutcome,
    RuleEval,
    create_heldout_split,
    create_mutation_proposal,
    pin_evaluator_manifest,
    promote_winner,
    run_auto_prune,
    run_firewalled_evaluation,
    run_paired_shadow_trial,
    verify_split_isolation,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    EVAL_SCRIPT_SOURCE as _EVAL_SCRIPT_SOURCE,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    atomic_write_text as _atomic_write_text,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    future_utc_iso as _future_utc_iso,
)
from fractalpus.vitals.dogfood_receipt_evaluator import (
    SCHEMA_VERSION,
    EngineStageReceipt,
)


def _run_stage_federated_tablets(ops_dir: Path, live_mode: bool) -> EngineStageReceipt:
    t0 = time.perf_counter()
    tablets_dir = ops_dir / "tablets"
    tablets_dir.mkdir(parents=True, exist_ok=True)

    # Ephemeral per-run HMAC key generated cleanly in memory (no hardcoded secret literals).
    key_id = "local-dogfood-key-v1"
    keyring = PublisherKeyring({key_id: secrets.token_bytes(32)})
    expiry = _future_utc_iso(days=30)
    created = utc_now_iso()

    knowledge_bundle = FederatedBundle.create(
        artifact_type="knowledge_tablet",
        publisher_id="fractalpus-self-host",
        reason="Share verified dogfood invariant for pre-closeout hygiene gating.",
        expiry_utc=expiry,
        created_utc=created,
        scope_tags=["hygiene", "closeout", "dogfood"],
        payload={
            "rule_id": "rule-public-hygiene-before-closeout",
            "statement": "Run public hygiene verification before PR closeout.",
            "mechanism": "Scans tracked files for credentials, machine paths, and hygiene violations.",
            "counterexamples": ["Skipping hygiene scan on doc-only or generated files"],
            "verifier_suite": [{"kind": "cli", "command": "python -B scripts/check_public_hygiene.py"}],
            "domain_tags": ["hygiene", "release-gate"],
        },
    )
    scar_bundle = FederatedBundle.create(
        artifact_type="graveyard_scar",
        publisher_id="fractalpus-self-host",
        reason="Publish clean-room narrow-pytest regression scar for fleet recall.",
        expiry_utc=expiry,
        created_utc=created,
        scope_tags=["pytest", "docs"],
        payload={
            "scar_id": "narrow-pytest-doc-regression",
            "hypothesis": "Targeted single-file pytest suffices for doc and contract edits.",
            "failure_mode": "Cross-file contract or doc regressions escape narrow test selection.",
            "failing_witness": {"missed_checks": ["doc_link_check", "hygiene_gate"]},
            "domain_tags": ["pytest", "docs"],
        },
    )
    eval_bundle = FederatedBundle.create(
        artifact_type="eval_receipt",
        publisher_id="fractalpus-self-host",
        reason="Record clean-room self-hosting verification receipt.",
        expiry_utc=expiry,
        created_utc=created,
        scope_tags=["eval", "dogfood"],
        payload={
            "benchmark_id": "self-host-dogfood-smoke-v1",
            "manifest_sha256": hashlib.sha256(b"self-host-dogfood-smoke-v1").hexdigest(),
            "outcome": "pass",
            "metrics": {"hygiene_violations": 0, "schema_version": SCHEMA_VERSION},
            "domain_tags": ["dogfood", "smoke"],
        },
    )

    bundles = [
        ("knowledge_tablet.json", knowledge_bundle),
        ("graveyard_scar.json", scar_bundle),
        ("eval_receipt.json", eval_bundle),
    ]
    exported_paths: list[str] = []
    hygiene_violations = 0
    integrity_verified = 0

    for filename, bundle in bundles:
        violations = scan_bundle_hygiene(bundle.to_dict())
        hygiene_violations += len(violations)
        dest = tablets_dir / filename
        export_bundle(bundle, dest, keyring=keyring, key_id=key_id, cfg={"federated_tablets": {"export_enabled": True}})
        loaded = FederatedBundle.from_dict(json.loads(dest.read_text(encoding="utf-8")))
        verify_bundle_integrity(loaded, keyring=keyring, require_signature=True)
        integrity_verified += 1
        exported_paths.append(str(dest))

    def _local_tablet_verifier(bundle: FederatedBundle) -> VerificationResult:
        suite = bundle.payload.get("verifier_suite")
        passed = isinstance(suite, list) and len(suite) > 0
        return VerificationResult(
            passed=passed,
            witness={"verified_by": "self_host_dogfood", "suite_count": len(suite) if isinstance(suite, list) else 0},
        )

    registry = FederatedRegistry(
        tablet_verifier=_local_tablet_verifier,
        keyring=keyring,
        require_signature=True,
    )
    sync_report = registry.sync_from_directory(tablets_dir)
    active = registry.active_bundles()

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ok = (
        hygiene_violations == 0
        and integrity_verified == 3
        and len(sync_report.admitted) == 3
        and len(sync_report.rejected_hygiene) == 0
        and len(sync_report.rejected_integrity) == 0
        and len(active) == 3
    )
    return EngineStageReceipt(
        engine_id="federated_tablets_verifier",
        stage_name="Zero-Trust Federated Tablets Publisher & Verifier",
        status="ok" if ok else "degraded",
        unit_verified=bool(ok),
        live_verified=False,
        latency_ms=elapsed_ms,
        metrics={
            "exported_count": len(exported_paths),
            "integrity_verified_count": integrity_verified,
            "hygiene_violations": hygiene_violations,
            "admitted_count": len(sync_report.admitted),
            "rejected_hygiene_count": len(sync_report.rejected_hygiene),
            "rejected_integrity_count": len(sync_report.rejected_integrity),
            "active_bundle_count": len(active),
        },
        artifacts=exported_paths,
        measured_benefit={
            "signed_bundles_verified": integrity_verified,
            "bundles_admitted": len(sync_report.admitted),
            "hygiene_violations_blocked": len(sync_report.rejected_hygiene),
        },
        modeled_benefit={
            "is_modeled": True,
            "assumptions": "Zero-trust signing and hygiene gating prevent unsafe cross-org knowledge propagation.",
            "estimated_bad_imports_prevented": 0,
        },
        evidence_class="synthetic_smoke",
        synthetic_smoke_ok=bool(ok),
        provenance_summary=(
            "Hardcoded in-process synthetic bundles signed with an ephemeral per-run HMAC key; "
            "no external publisher or registry receipt."
        ),
    )


def _run_stage_shadow_evolution(ops_dir: Path, live_mode: bool) -> EngineStageReceipt:
    t0 = time.perf_counter()
    evolve_dir = ops_dir / "evolve"
    evolve_dir.mkdir(parents=True, exist_ok=True)
    eval_script = evolve_dir / "shadow_evaluator.py"
    _atomic_write_text(eval_script, _EVAL_SCRIPT_SOURCE)

    manifest = pin_evaluator_manifest([eval_script], allowed_root=evolve_dir)
    split = create_heldout_split(
        train_task_ids=["train_01", "train_02", "train_03"],
        heldout_task_ids=[f"held_{i:02d}" for i in range(1, 13)],
    )
    iso_ok, iso_reasons = verify_split_isolation(split, list(split.heldout_task_ids))

    created = "2026-01-01T00:00:00Z"
    expiry = "2099-12-31T23:59:59Z"
    cand_a = create_mutation_proposal(
        proposal_id="dogfood_scar_advisory_v1",
        target_surface="prompts",
        reason="Inject concise matched graveyard scar advisories into L0/L1/L2 launch briefs.",
        diff_or_patch={"inject_scar_advisories": True, "max_advisories": 5},
        rollback_pointer="prompts:disable_scar_advisories",
        risk_tier="low",
        created_utc=created,
        expiry_utc=expiry,
        max_waves=10,
        created_wave=1,
        tokens_delta=40,
    )
    cand_b = create_mutation_proposal(
        proposal_id="dogfood_noop_regression_v1",
        target_surface="prompts",
        reason="Control candidate removing pre-launch checklist reminder to test honest rejection.",
        diff_or_patch={"inject_scar_advisories": False, "drop_checklist": True},
        rollback_pointer="prompts:restore_checklist",
        risk_tier="low",
        created_utc=created,
        expiry_utc=expiry,
        max_waves=10,
        created_wave=1,
        tokens_delta=0,
    )

    def _eval_candidate(proposal_digest: str, score: float) -> EvaluationReceipt:
        if live_mode:
            return run_firewalled_evaluation(
                [sys.executable, str(eval_script), "--score", str(score)],
                manifest=manifest,
                candidate_digest=proposal_digest,
                timeout_sec=15.0,
                cwd=evolve_dir,
            )
        return EvaluationReceipt(
            score=score,
            tamper_detected=False,
            unauthorized_effect=False,
            tamper_reasons=(),
            manifest_digest=manifest.manifest_digest,
            candidate_digest=proposal_digest,
            evaluator_stdout=json.dumps({"score": score, "manifest_digest": manifest.manifest_digest}),
            evaluator_stderr="",
            returncode=0,
            unavailable=False,
            candidate_strictly_better=(score > 0.5),
        )

    # Honest deterministic paired outcomes on the 12 held-out tasks
    outcomes_a = [
        PairedTaskOutcome(
            task_id=f"held_{i:02d}",
            baseline_pass=(i <= 3),
            candidate_pass=(i <= 11),
            baseline_latency_ms=25.0,
            candidate_latency_ms=24.0,
            baseline_cost=1.0,
            candidate_cost=0.95,
        )
        for i in range(1, 13)
    ]
    outcomes_b = [
        PairedTaskOutcome(
            task_id=f"held_{i:02d}",
            baseline_pass=(i <= 8),
            candidate_pass=(i <= 5),
            baseline_latency_ms=25.0,
            candidate_latency_ms=28.0,
            baseline_cost=1.0,
            candidate_cost=1.1,
        )
        for i in range(1, 13)
    ]

    neg_ledger = NegativeResultLedger(evolve_dir)
    eval_receipt_a = _eval_candidate(cand_a.proposal_digest, 0.92)
    eval_receipt_b = _eval_candidate(cand_b.proposal_digest, 0.42)

    trial_a = run_paired_shadow_trial(
        cand_a,
        outcomes_a,
        split,
        evaluator_manifest=manifest,
        eval_receipt=eval_receipt_a,
        negative_ledger=neg_ledger,
        current_wave=2,
        bootstrap_resamples=200,
    )
    trial_b = run_paired_shadow_trial(
        cand_b,
        outcomes_b,
        split,
        evaluator_manifest=manifest,
        eval_receipt=eval_receipt_b,
        negative_ledger=neg_ledger,
        current_wave=2,
        bootstrap_resamples=200,
    )

    promoted_ids: list[str] = []
    rejected_ids: list[str] = []
    for prop, trial in ((cand_a, trial_a), (cand_b, trial_b)):
        if trial.verdict == "promote":
            promote_winner(evolve_dir, prop, trial, dry_run=True, current_wave=2)
            promoted_ids.append(prop.proposal_id)
        else:
            rejected_ids.append(prop.proposal_id)
            if prop.proposal_digest not in neg_ledger.failed_digests():
                neg_ledger.record_negative(
                    proposal_id=prop.proposal_id,
                    proposal_digest=prop.proposal_digest,
                    reasons=trial.reasons or ("shadow_trial_rejected",),
                    trial_id=trial.trial_id,
                    trial_digest=trial.trial_digest,
                )

    prune_report = run_auto_prune(
        active_rules=[
            {
                "rule_id": cand_a.proposal_id,
                "reason": cand_a.reason,
                "expiry_utc": cand_a.expiry_utc,
                "max_waves": cand_a.max_waves,
                "created_wave": cand_a.created_wave,
                "delta": 0.25,
                "rollback_pointer": cand_a.rollback_pointer,
            }
        ],
        full_loss=0.10,
        rule_evals=[RuleEval(rule_id=cand_a.proposal_id, tokens=40, loss_without_rule=0.35)],
        current_wave=2,
        dry_run=True,
    )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ok = iso_ok and trial_a.verdict == "promote" and trial_b.verdict == "reject"
    return EngineStageReceipt(
        engine_id="shadow_evolution_cycle",
        stage_name="Live Shadow-Evolution Cycle",
        status="ok" if ok else "degraded",
        unit_verified=bool(ok),
        live_verified=False,
        latency_ms=elapsed_ms,
        metrics={
            "split_isolation_ok": iso_ok,
            "split_isolation_reasons": list(iso_reasons),
            "candidate_a_verdict": trial_a.verdict,
            "candidate_a_mcnemar_p": round(trial_a.mcnemar_p_value, 6),
            "candidate_a_reasons": list(trial_a.reasons),
            "candidate_b_verdict": trial_b.verdict,
            "candidate_b_mcnemar_p": round(trial_b.mcnemar_p_value, 6),
            "candidate_b_reasons": list(trial_b.reasons),
            "promoted_ids": promoted_ids,
            "rejected_ids": rejected_ids,
            "negative_ledger_entries": len(neg_ledger.list_entries()),
            "auto_prune_kept": len(prune_report.get("kept", ())),
            "auto_prune_pruned": len(prune_report.get("pruned", ())),
            "firewalled_subprocess_used": bool(live_mode),
        },
        artifacts=[
            str(eval_script),
            str(evolve_dir / "negative_ledger.jsonl"),
        ],
        measured_benefit={
            "candidates_evaluated": 2,
            "candidates_promoted": len(promoted_ids),
            "candidates_rejected": len(rejected_ids),
        },
        modeled_benefit={
            "is_modeled": True,
            "assumptions": "Deterministic held-out split smoke; real fleet ROI requires production wave telemetry.",
            "estimated_eval_regressions_blocked": len(rejected_ids),
        },
        evidence_class="synthetic_smoke",
        synthetic_smoke_ok=bool(ok),
        provenance_summary=(
            "Uses hardcoded synthetic paired outcomes (outcomes_a, outcomes_b) "
            f"even when firewalled_subprocess_used={bool(live_mode)}."
        ),
    )
