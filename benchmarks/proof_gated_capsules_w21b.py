"""W21-B Proof-Gated Capsules Benchmark: PCC + Regime-Precondition + NSVIF Gate.

Pure-stdlib (`python -I` compatible) paired benchmark harness comparing three arms:
  1. ``no_capsule_baseline``
  2. ``ungated_cegis_ratchet``
  3. ``proof_gated_cegis_ratchet``

Across ``n >= 30`` paired blind worlds (balanced across ``modulus_shift``,
``phase_threshold``, ``hybrid_mod_threshold``) with strictly zero leakage of
``test_pairs`` into synthesis or precondition inference, plus an adversarial
proof-rejection suite verifying 100% sound rejection with counterexample witnesses.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, replace
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from typing import Any, Callable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.alchemy_grid import paired_sign_flip_permutation_pvalue
from benchmarks.invention_transfer_h4_j6 import (
    BlindWorld,
    DEFAULT_N_WORLDS,
    DEFAULT_SEED,
    REGIMES,
    WorldArmResult,
    compute_arm_summary,
    compute_manifest_and_receipt,
    compute_paired_comparison,
    distill_gen0_capsules,
    generate_blind_worlds,
)
from benchmarks.wire_protocol_bench import mcnemar_exact_test, wilson_ci
from fractalpus.invention_synthesizer import (
    ASTNode,
    CEGISSynthesizer,
    CapsuleArchive,
    CapsuleTamperError,
    RepoAirgapError,
    TraceExample,
    build_capsule,
    eval_ast,
    execute_capsule,
)
from fractalpus.proof_verifier import (
    Interval,
    NSVIFConstraintChecker,
    ProofCertificate,
    ProofVerificationError,
    RegimePreconditionGate,
    certify_capsule,
    verify_ast_node_safety,
    verify_certificate,
    verify_policy_safety,
)
from fractalpus.rsi.policy_mutator import PolicyProgram, PolicySurface

ARMS: tuple[str, ...] = (
    "no_capsule_baseline",
    "ungated_cegis_ratchet",
    "proof_gated_cegis_ratchet",
)

DEFAULT_INPUT_DOMAINS: dict[str, Interval] = {"x": Interval(-20.0, 40.0)}


@dataclass(frozen=True)
class AdversarialCaseResult:
    """Outcome of one adversarial proof-rejection test case."""

    case_id: str
    rejected: bool
    has_witness_or_error: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _distill_and_certify_gen0_capsules(
    archive: CapsuleArchive,
    *,
    seed: int = DEFAULT_SEED,
    input_domains: dict[str, Interval],
    n_gen0_worlds: int = 12,
) -> tuple[int, dict[str, ProofCertificate]]:
    """Distill Gen-0 capsules and certify each with its Gen-0 ``train_pairs``."""
    gen0_seed = seed ^ 0x9E3779B9
    gen0_worlds = [
        w
        for w in generate_blind_worlds(n_worlds=n_gen0_worlds * 2, seed=gen0_seed)
        if w.regime in ("modulus_shift", "phase_threshold")
    ][:n_gen0_worlds]

    saved = 0
    certs: dict[str, ProofCertificate] = {}
    synth = CEGISSynthesizer(max_depth=4, max_iterations=32)
    for world in gen0_worlds:
        train_examples = [
            TraceExample(inputs={"x": x}, output=bool(y)) for x, y in world.train_pairs
        ]

        def _gen0_verifier(
            node: Any,
            pairs: tuple[tuple[int, int], ...] = world.train_pairs,
        ) -> TraceExample | None:
            for x_val, y_val in pairs:
                try:
                    pred = eval_ast(node, {"x": x_val})
                except (ZeroDivisionError, ValueError, KeyError, RuntimeError):
                    return TraceExample(inputs={"x": x_val}, output=bool(y_val))
                if pred != bool(y_val):
                    return TraceExample(inputs={"x": x_val}, output=bool(y_val))
            return None

        result = synth.synthesize(
            train_examples,
            input_vars=("x",),
            verifier_fn=_gen0_verifier,
            mod_choices=(5, 7, 11),
        )
        if result.verified:
            cap = build_capsule(
                name=f"gen0_{world.regime}_{world.world_id}",
                program=result.program,
                input_vars=("x",),
                repo_id=archive.repo_id,
                domain_tags=(world.regime, "gen0"),
                verification_summary={"iterations": result.iterations},
            )
            archive.save_capsule(cap)
            saved += 1
            try:
                certs[cap.capsule_id] = certify_capsule(
                    cap,
                    input_domains,
                    train_pairs=world.train_pairs,
                    regime_tag=world.regime,
                )
            except ProofVerificationError:
                continue
    return saved, certs


def default_arm_runner(
    world: BlindWorld,
    arm: str,
    *,
    archive: CapsuleArchive | None = None,
    certs: dict[str, ProofCertificate] | None = None,
    gate: RegimePreconditionGate | None = None,
) -> WorldArmResult:
    """Run one paired arm on a blind world with zero ``test_pairs`` leakage."""
    if arm not in ARMS:
        raise ValueError(f"Unknown arm: {arm}")

    train_examples = [
        TraceExample(inputs={"x": x}, output=bool(y)) for x, y in world.train_pairs
    ]
    if arm == "no_capsule_baseline":
        synth = CEGISSynthesizer(max_depth=2, max_iterations=16)
    else:
        synth = CEGISSynthesizer(max_depth=4, max_iterations=32)

    prior_capsules: tuple[Any, ...] = ()
    if arm == "ungated_cegis_ratchet" and archive is not None:
        try:
            prior_capsules = tuple(archive.list_capsules())
        except (CapsuleTamperError, RepoAirgapError) as exc:
            return WorldArmResult(
                world_id=world.world_id,
                regime=world.regime,
                arm=arm,
                passed=False,
                accuracy=0.0,
                steps=0,
                capsule_used=False,
                error=str(exc),
            )
    elif arm == "proof_gated_cegis_ratchet" and archive is not None:
        try:
            all_caps = archive.list_capsules()
        except (CapsuleTamperError, RepoAirgapError) as exc:
            return WorldArmResult(
                world_id=world.world_id,
                regime=world.regime,
                arm=arm,
                passed=False,
                accuracy=0.0,
                steps=0,
                capsule_used=False,
                error=str(exc),
            )
        active_gate = gate or RegimePreconditionGate()
        admitted: list[Any] = []
        for cap in all_caps:
            cert = certs.get(cap.capsule_id) if certs is not None else None
            if cert is None:
                continue
            ok, _reason, _witness = active_gate.check_transfer(
                cap,
                cert,
                world.train_pairs,
            )
            if ok:
                admitted.append(cap)
        prior_capsules = tuple(admitted)

    def _verifier(node: Any) -> TraceExample | None:
        for x_val, y_val in world.train_pairs:
            try:
                pred = eval_ast(node, {"x": x_val})
            except (ZeroDivisionError, ValueError, KeyError, RuntimeError):
                return TraceExample(inputs={"x": x_val}, output=bool(y_val))
            if pred != bool(y_val):
                return TraceExample(inputs={"x": x_val}, output=bool(y_val))
        return None

    result = synth.synthesize(
        train_examples,
        input_vars=("x",),
        verifier_fn=_verifier,
        mod_choices=(5, 7, 11),
        prior_capsules=prior_capsules,
    )

    correct = 0
    for x_val, y_val in world.test_pairs:
        try:
            pred = eval_ast(result.program, {"x": x_val})
        except (ZeroDivisionError, ValueError, KeyError, RuntimeError):
            pred = None
        if pred == bool(y_val):
            correct += 1
    accuracy = correct / len(world.test_pairs) if world.test_pairs else 0.0
    passed = bool(result.verified and accuracy == 1.0)
    capsule_used = bool(result.composed_from)

    if arm == "proof_gated_cegis_ratchet" and archive is not None and passed:
        cap = build_capsule(
            name=f"{world.regime}_{world.world_id}",
            program=result.program,
            input_vars=("x",),
            repo_id=archive.repo_id,
            domain_tags=(world.regime,),
            parent_capsule_ids=result.composed_from,
            verification_summary={"accuracy": accuracy, "iterations": result.iterations},
        )
        try:
            _ = certify_capsule(
                cap,
                DEFAULT_INPUT_DOMAINS,
                train_pairs=world.train_pairs,
                regime_tag=world.regime,
            )
        except ProofVerificationError as exc:
            return WorldArmResult(
                world_id=world.world_id,
                regime=world.regime,
                arm=arm,
                passed=False,
                accuracy=accuracy,
                steps=result.iterations,
                capsule_used=capsule_used,
                error=str(exc),
            )
        _ = execute_capsule(cap, {"x": world.test_pairs[0][0]})

    return WorldArmResult(
        world_id=world.world_id,
        regime=world.regime,
        arm=arm,
        passed=passed,
        accuracy=accuracy,
        steps=result.iterations,
        capsule_used=capsule_used,
    )


def run_adversarial_proof_suite() -> dict[str, Any]:
    """Run adversarial proof-rejection checks and verify 100% sound rejection."""
    cases: list[AdversarialCaseResult] = []

    # 1. Division / modulo by zero in ASTNode
    div_zero_node = ASTNode(
        op="MOD",
        args=(ASTNode(op="VAR", args=("x",)), ASTNode(op="CONST", args=(0,))),
    )
    div_report = verify_ast_node_safety(div_zero_node, DEFAULT_INPUT_DOMAINS)
    cases.append(
        AdversarialCaseResult(
            case_id="ast_mod_by_zero",
            rejected=not div_report.proved,
            has_witness_or_error=len(div_report.witnesses) > 0,
            detail=div_report.obligations[0].detail if div_report.obligations else "",
        )
    )

    # 2. Out-of-bounds backoff in PolicyProgram
    oob_source = (
        "# EVOLVE-BLOCK-START\n"
        "def watch_backoff_seconds(retry_count, base=1.0, max_s=60.0):\n"
        "    return max_s + 10.0\n"
        "# EVOLVE-BLOCK-END\n"
    )
    oob_program = PolicyProgram(
        program_id="adv_oob_backoff",
        surface=PolicySurface.WATCH_BACKOFF,
        function_name="watch_backoff_seconds",
        source_code=oob_source,
        params={"base": 1.0, "max_s": 60.0},
        ast_node_count=5,
        evolve_block_hash=hashlib.sha256(oob_source.encode("utf-8")).hexdigest(),
    )
    oob_report = verify_policy_safety(
        oob_program,
        input_domains={
            "retry_count": Interval(0.0, 10.0),
            "base": Interval(1.0, 1.0),
            "max_s": Interval(60.0, 60.0),
        },
        bounds=(1.0, 60.0),
        monotonic_var="retry_count",
    )
    cases.append(
        AdversarialCaseResult(
            case_id="policy_oob_backoff",
            rejected=not oob_report.proved,
            has_witness_or_error=len(oob_report.witnesses) > 0,
            detail=f"witnesses={len(oob_report.witnesses)}",
        )
    )

    # 3. Tampered ProofCertificate
    safe_node = ASTNode(
        op="GE",
        args=(ASTNode(op="VAR", args=("x",)), ASTNode(op="CONST", args=(5,))),
    )
    safe_cap = build_capsule(
        name="safe_threshold",
        program=safe_node,
        input_vars=("x",),
        repo_id="w21b_adv",
        domain_tags=("phase_threshold",),
    )
    valid_cert = certify_capsule(safe_cap, DEFAULT_INPUT_DOMAINS, regime_tag="phase_threshold")
    tampered_cert = replace(valid_cert, proof_sha256="0" * 64)
    ok_tamper, reason_tamper = verify_certificate(
        tampered_cert,
        safe_cap,
        input_domains=DEFAULT_INPUT_DOMAINS,
    )
    cases.append(
        AdversarialCaseResult(
            case_id="tampered_certificate_sha256",
            rejected=not ok_tamper,
            has_witness_or_error=bool(reason_tamper),
            detail=reason_tamper,
        )
    )

    # 4. NSVIF airgap / forbidden-path / banned-model violation
    checker = NSVIFConstraintChecker()
    nsvif_report = checker.check(
        {
            "file_ownership": {"worker_a": ["benchmarks/proof_gated_capsules_w21b.py"]},
            "paths": ["fractalpus/proof_verifier.py", ".env"],
            "models": ["opus"],
            "budget": -1.0,
        }
    )
    cases.append(
        AdversarialCaseResult(
            case_id="nsvif_airgap_and_budget_violation",
            rejected=not nsvif_report.passed,
            has_witness_or_error=len(nsvif_report.violations) > 0,
            detail=f"violations={len(nsvif_report.violations)}",
        )
    )

    total = len(cases)
    rejected_count = sum(1 for c in cases if c.rejected and c.has_witness_or_error)
    return {
        "total": total,
        "rejected": rejected_count,
        "sound_rejection_rate": rejected_count / total if total else 0.0,
        "all_rejected": rejected_count == total and total > 0,
        "cases": [c.to_dict() for c in cases],
    }


def determine_verdict(
    gated_vs_baseline: dict[str, Any],
    gated_vs_ungated: dict[str, Any],
    adversarial_suite: dict[str, Any],
    alpha: float = 0.05,
) -> str:
    """Return honest verdict: CONFIRMED, REJECTED, or INCONCLUSIVE."""
    if not adversarial_suite.get("all_rejected", False):
        return "REJECTED"
    p_base = float(gated_vs_baseline["mcnemar_exact_p"])
    d_base = float(gated_vs_baseline["accuracy_diff_mean"])
    d_ungated = float(gated_vs_ungated["accuracy_diff_mean"])
    if p_base < alpha and d_base > 0.0 and d_ungated >= 0.0:
        return "CONFIRMED"
    if d_base < 0.0 and p_base < alpha:
        return "REJECTED"
    return "INCONCLUSIVE"


def run_benchmark(
    *,
    n_worlds: int = DEFAULT_N_WORLDS,
    seed: int = DEFAULT_SEED,
    arm_runner: Callable[[BlindWorld, str], WorldArmResult] | None = None,
) -> dict[str, Any]:
    """Execute all 3 paired arms across ``n_worlds`` blind worlds + adversarial suite."""
    if n_worlds < 30:
        raise ValueError("n_worlds must be >= 30 for W21-B paired benchmark")
    worlds = generate_blind_worlds(n_worlds=n_worlds, seed=seed)
    by_arm: dict[str, list[WorldArmResult]] = {arm: [] for arm in ARMS}

    with tempfile.TemporaryDirectory(prefix="w21b_proof_capsules_") as tmp_dir:
        archive = CapsuleArchive(store_dir=tmp_dir, repo_id="w21b_benchmark")
        gen0_count, certs = _distill_and_certify_gen0_capsules(
            archive,
            seed=seed,
            input_domains=DEFAULT_INPUT_DOMAINS,
        )
        gate = RegimePreconditionGate()
        for world in worlds:
            for arm in ARMS:
                if arm_runner is not None:
                    by_arm[arm].append(arm_runner(world, arm))
                else:
                    by_arm[arm].append(
                        default_arm_runner(
                            world,
                            arm,
                            archive=archive,
                            certs=certs,
                            gate=gate,
                        )
                    )

    arm_summaries = {arm: compute_arm_summary(by_arm[arm]) for arm in ARMS}
    regime_breakdown: dict[str, dict[str, Any]] = {}
    for regime in REGIMES:
        regime_breakdown[regime] = {
            arm: compute_arm_summary([r for r in by_arm[arm] if r.regime == regime])
            for arm in ARMS
        }

    gated_vs_baseline = compute_paired_comparison(
        by_arm["no_capsule_baseline"],
        by_arm["proof_gated_cegis_ratchet"],
        seed=seed,
    )
    gated_vs_ungated = compute_paired_comparison(
        by_arm["ungated_cegis_ratchet"],
        by_arm["proof_gated_cegis_ratchet"],
        seed=seed,
    )
    adversarial_suite = run_adversarial_proof_suite()
    verdict = determine_verdict(gated_vs_baseline, gated_vs_ungated, adversarial_suite)

    report: dict[str, Any] = {
        "benchmark": "proof_gated_capsules_w21b",
        "n_worlds": n_worlds,
        "seed": seed,
        "gen0_capsules_distilled": gen0_count,
        "arms": arm_summaries,
        "regimes": regime_breakdown,
        "comparisons": {
            "proof_gated_vs_no_capsule_baseline": gated_vs_baseline,
            "proof_gated_vs_ungated_cegis_ratchet": gated_vs_ungated,
        },
        "adversarial_suite": adversarial_suite,
        "verdict": verdict,
        "worlds": [w.to_dict() for w in worlds],
    }
    report["manifest"] = compute_manifest_and_receipt(report)
    return report


def render_markdown_report(report: dict[str, Any]) -> str:
    """Render a concise Markdown summary of the W21-B benchmark report."""
    lines = [
        "# W21-B Proof-Gated Capsules Benchmark",
        "",
        f"- **Worlds:** {report['n_worlds']} (seed `{report['seed']}`)",
        f"- **Verdict:** `{report['verdict']}`",
        f"- **Adversarial Rejection:** {report['adversarial_suite']['rejected']}/{report['adversarial_suite']['total']}",
        f"- **Receipt SHA-256:** `{report['manifest']['receipt_sha256']}`",
        "",
        "## Arm Summary",
        "",
        "| Arm | Passed | Total | Pass Rate | Wilson 95% CI | Mean Accuracy |",
        "| --- | ---: | ---: | ---: | --- | ---: |",
    ]
    for arm in ARMS:
        s = report["arms"][arm]
        ci = s["wilson_ci_95"]
        lines.append(
            f"| `{arm}` | {s['passed']} | {s['total']} | {s['pass_rate']:.3f} "
            f"| [{ci[0]:.3f}, {ci[1]:.3f}] | {s['mean_accuracy']:.3f} |"
        )
    lines.extend([
        "",
        "## Paired Statistical Comparisons",
        "",
        "| Comparison | McNemar Exact p | Sign-Flip Perm p | Method | Accuracy Diff Mean |",
        "| --- | ---: | ---: | --- | ---: |",
    ])
    for key in (
        "proof_gated_vs_no_capsule_baseline",
        "proof_gated_vs_ungated_cegis_ratchet",
    ):
        comp = report["comparisons"][key]
        perm = comp["sign_flip_permutation"]
        lines.append(
            f"| `{key}` | {comp['mcnemar_exact_p']:.6g} | {perm['p_value']:.6g} "
            f"| `{perm['method']}` | {comp['accuracy_diff_mean']:+.4f} |"
        )
    lines.extend([
        "",
        "## Per-Regime Breakdown",
        "",
        "| Regime | Arm | Passed | Total | Pass Rate | Mean Accuracy |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ])
    for regime in REGIMES:
        for arm in ARMS:
            s = report["regimes"][regime][arm]
            lines.append(
                f"| `{regime}` | `{arm}` | {s['passed']} | {s['total']} "
                f"| {s['pass_rate']:.3f} | {s['mean_accuracy']:.3f} |"
            )
    lines.extend([
        "",
        "## Adversarial Proof Rejection Suite",
        "",
        "| Case | Rejected | Witness/Error | Detail |",
        "| --- | --- | --- | --- |",
    ])
    for case in report["adversarial_suite"]["cases"]:
        lines.append(
            f"| `{case['case_id']}` | `{case['rejected']}` "
            f"| `{case['has_witness_or_error']}` | {case['detail']} |"
        )
    return "\n".join(lines)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run W21-B proof-gated capsules benchmark.")
    parser.add_argument("--n-worlds", type=int, default=DEFAULT_N_WORLDS)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--output-json", type=Path, default=None)
    parser.add_argument("--output-md", type=Path, default=None)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    report = run_benchmark(n_worlds=args.n_worlds, seed=args.seed)
    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(json.dumps(report, indent=2), encoding="utf-8")
    if args.output_md is not None:
        args.output_md.parent.mkdir(parents=True, exist_ok=True)
        args.output_md.write_text(render_markdown_report(report), encoding="utf-8")
    print(
        json.dumps(
            {
                "verdict": report["verdict"],
                "n_worlds": report["n_worlds"],
                "adversarial_all_rejected": report["adversarial_suite"]["all_rejected"],
                "receipt_sha256": report["manifest"]["receipt_sha256"],
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
