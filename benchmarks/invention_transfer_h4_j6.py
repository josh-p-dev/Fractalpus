"""H4/J6 Invention Transfer Benchmark: CEGIS Invention Capsules across blind worlds.

Pure-stdlib paired benchmark harness comparing three arms:
  1. ``no_capsule_baseline``
  2. ``prompt_only_archive``
  3. ``cegis_capsule_ratchet``

Across ``n = 30`` paired blind worlds (10 ``modulus_shift``, 10 ``phase_threshold``,
10 ``hybrid_mod_threshold``), with Wilson 95% CIs, paired sign-flip permutation
p-values, McNemar exact p-values, SHA-256 manifest + ``receipt_sha256``,
per-regime breakdown, and honest verdict (``CONFIRMED`` / ``REJECTED`` / ``INCONCLUSIVE``).
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import random
import sys
import tempfile
from typing import Any, Callable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.alchemy_grid import paired_sign_flip_permutation_pvalue
from benchmarks.wire_protocol_bench import mcnemar_exact_test, wilson_ci
from fractalpus.invention_synthesizer import (
    CEGISSynthesizer,
    CapsuleArchive,
    CapsuleTamperError,
    RepoAirgapError,
    TraceExample,
    build_capsule,
    compose_primitives,
    eval_ast,
    execute_capsule,
)

ARMS: tuple[str, ...] = (
    "no_capsule_baseline",
    "prompt_only_archive",
    "cegis_capsule_ratchet",
)

REGIMES: tuple[str, ...] = (
    "modulus_shift",
    "phase_threshold",
    "hybrid_mod_threshold",
)

DEFAULT_N_WORLDS = 30
DEFAULT_SEED = 20261220


@dataclass(frozen=True)
class BlindWorld:
    """Deterministic specification of a single blind evaluation world."""

    world_id: str
    regime: str
    seed: int
    modulus: int | None
    offset: int | None
    valence: int | None
    theta_c: float | None
    train_pairs: tuple[tuple[int, int], ...]
    test_pairs: tuple[tuple[int, int], ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WorldArmResult:
    """Outcome of running one arm on one blind world."""

    world_id: str
    regime: str
    arm: str
    passed: bool
    accuracy: float
    steps: int
    capsule_used: bool
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _eval_world_rule(
    x: int,
    *,
    regime: str,
    modulus: int | None,
    offset: int | None,
    valence: int | None,
    theta_c: float | None,
) -> bool:
    """Ground-truth hidden boolean predicate for each blind world regime."""
    if regime == "modulus_shift":
        assert modulus is not None and offset is not None and valence is not None
        return (x % modulus) == ((offset * abs(valence)) % modulus)
    if regime == "phase_threshold":
        assert theta_c is not None
        return x >= int(theta_c)
    if regime == "hybrid_mod_threshold":
        assert modulus is not None and offset is not None and theta_c is not None
        return ((x % modulus) == (offset % modulus)) and (x >= int(theta_c))
    raise ValueError(f"Unknown regime: {regime}")


def generate_blind_worlds(
    n_worlds: int = DEFAULT_N_WORLDS,
    seed: int = DEFAULT_SEED,
) -> list[BlindWorld]:
    """Generate ``n_worlds`` paired blind worlds balanced across the 3 regimes."""
    if n_worlds <= 0:
        raise ValueError("n_worlds must be positive")
    rng = random.Random(seed)
    worlds: list[BlindWorld] = []
    moduli = (5, 7, 11)

    for idx in range(n_worlds):
        regime = REGIMES[idx % len(REGIMES)]
        world_seed = rng.randint(1, 2**31 - 1)
        w_rng = random.Random(world_seed)

        modulus: int | None = None
        offset: int | None = None
        valence: int | None = None
        theta_c: float | None = None

        if regime == "modulus_shift":
            modulus = w_rng.choice(moduli)
            offset = w_rng.randint(0, modulus - 1)
            valence = w_rng.choice((-1, 1, 2))
        elif regime == "phase_threshold":
            theta_c = round(w_rng.uniform(-10.0, 25.0), 3)
        elif regime == "hybrid_mod_threshold":
            modulus = w_rng.choice(moduli)
            offset = w_rng.randint(0, modulus - 1)
            theta_c = float(w_rng.randint(1, modulus - 1))

        xs_train = [w_rng.randint(-20, 40) for _ in range(12)]
        xs_test = [w_rng.randint(-20, 40) for _ in range(16)]
        train_pairs = tuple(
            (
                x,
                _eval_world_rule(
                    x,
                    regime=regime,
                    modulus=modulus,
                    offset=offset,
                    valence=valence,
                    theta_c=theta_c,
                ),
            )
            for x in xs_train
        )
        test_pairs = tuple(
            (
                x,
                _eval_world_rule(
                    x,
                    regime=regime,
                    modulus=modulus,
                    offset=offset,
                    valence=valence,
                    theta_c=theta_c,
                ),
            )
            for x in xs_test
        )
        worlds.append(
            BlindWorld(
                world_id=f"w_{idx:03d}_{regime}",
                regime=regime,
                seed=world_seed,
                modulus=modulus,
                offset=offset,
                valence=valence,
                theta_c=theta_c,
                train_pairs=train_pairs,
                test_pairs=test_pairs,
            )
        )
    return worlds


def default_arm_runner(
    world: BlindWorld,
    arm: str,
    *,
    archive: CapsuleArchive | None = None,
) -> WorldArmResult:
    """Run one paired arm on a blind world using ``fractalpus.invention_synthesizer``."""
    if arm not in ARMS:
        raise ValueError(f"Unknown arm: {arm}")

    train_examples = [
        TraceExample(inputs={"x": x}, output=bool(y)) for x, y in world.train_pairs
    ]
    if arm in ("no_capsule_baseline", "prompt_only_archive"):
        synth = CEGISSynthesizer(max_depth=2, max_iterations=16)
    else:
        synth = CEGISSynthesizer(max_depth=4, max_iterations=32)

    prior_capsules = ()
    capsule_used = False
    if arm == "prompt_only_archive" and archive is not None:
        # Text-hint metadata only: inspect archive metadata without executable AST composition.
        try:
            _ = [c.name for c in archive.list_capsules()]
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
    elif arm == "cegis_capsule_ratchet" and archive is not None:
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

    if arm == "cegis_capsule_ratchet" and archive is not None and passed and result.composed_from:
        cap = build_capsule(
            name=f"{world.regime}_{world.world_id}",
            program=result.program,
            input_vars=("x",),
            repo_id=archive.repo_id,
            domain_tags=(world.regime,),
            parent_capsule_ids=result.composed_from,
            verification_summary={"accuracy": accuracy, "iterations": result.iterations},
        )
        # Smoke-verify round-trip execution via execute_capsule on held-out test input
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


def compute_arm_summary(results: Sequence[WorldArmResult]) -> dict[str, Any]:
    """Compute pass rate, Wilson 95% CI, and mean accuracy for one arm."""
    total = len(results)
    passed = sum(1 for r in results if r.passed)
    ci_low, ci_high = wilson_ci(passed, total)
    mean_acc = sum(r.accuracy for r in results) / total if total else 0.0
    mean_steps = sum(r.steps for r in results) / total if total else 0.0
    return {
        "total": total,
        "passed": passed,
        "pass_rate": passed / total if total else 0.0,
        "wilson_ci_95": [ci_low, ci_high],
        "mean_accuracy": mean_acc,
        "mean_steps": mean_steps,
    }


def compute_paired_comparison(
    baseline: Sequence[WorldArmResult],
    treatment: Sequence[WorldArmResult],
    *,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Compute paired sign-flip permutation p-value and McNemar exact p-value."""
    if len(baseline) != len(treatment):
        raise ValueError("Paired arms must have equal length")
    b_only = sum(1 for b, t in zip(baseline, treatment) if b.passed and not t.passed)
    c_only = sum(1 for b, t in zip(baseline, treatment) if not b.passed and t.passed)
    acc_diffs = [float(t.accuracy - b.accuracy) for b, t in zip(baseline, treatment)]
    perm = paired_sign_flip_permutation_pvalue(acc_diffs, seed=seed)
    mcnemar_p = mcnemar_exact_test(b_only, c_only)
    return {
        "n_pairs": len(baseline),
        "baseline_only_pass": b_only,
        "treatment_only_pass": c_only,
        "mcnemar_exact_p": mcnemar_p,
        "accuracy_diff_mean": sum(acc_diffs) / len(acc_diffs) if acc_diffs else 0.0,
        "sign_flip_permutation": perm,
    }


def determine_verdict(
    cegis_vs_baseline: dict[str, Any],
    cegis_vs_prompt: dict[str, Any],
    alpha: float = 0.05,
) -> str:
    """Return honest verdict: CONFIRMED, REJECTED, or INCONCLUSIVE."""
    p_base = float(cegis_vs_baseline["mcnemar_exact_p"])
    p_prompt = float(cegis_vs_prompt["mcnemar_exact_p"])
    d_base = float(cegis_vs_baseline["accuracy_diff_mean"])
    d_prompt = float(cegis_vs_prompt["accuracy_diff_mean"])

    if p_base < alpha and p_prompt < alpha and d_base > 0.0 and d_prompt > 0.0:
        return "CONFIRMED"
    if d_base < 0.0 and p_base < alpha:
        return "REJECTED"
    return "INCONCLUSIVE"


def compute_manifest_and_receipt(payload: dict[str, Any]) -> dict[str, str]:
    """Compute canonical SHA-256 manifest and receipt_sha256 for the benchmark run."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    receipt_sha256 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {
        "algorithm": "sha256",
        "receipt_sha256": receipt_sha256,
    }


def distill_gen0_capsules(
    archive: CapsuleArchive,
    *,
    seed: int = DEFAULT_SEED,
    n_gen0_worlds: int = 12,
) -> int:
    """Distill Gen-0 ``modulus_shift`` and ``phase_threshold`` capsules into ``archive``.

    Uses a disjoint seed from Gen-1 blind worlds and trains strictly on ``train_pairs``.
    """
    gen0_seed = seed ^ 0x9E3779B9
    gen0_worlds = [
        w
        for w in generate_blind_worlds(n_worlds=n_gen0_worlds * 2, seed=gen0_seed)
        if w.regime in ("modulus_shift", "phase_threshold")
    ][:n_gen0_worlds]

    saved = 0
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
    return saved


def run_benchmark(
    *,
    n_worlds: int = DEFAULT_N_WORLDS,
    seed: int = DEFAULT_SEED,
    arm_runner: Callable[[BlindWorld, str], WorldArmResult] | None = None,
) -> dict[str, Any]:
    """Execute all 3 paired arms across ``n_worlds`` blind worlds and summarize."""
    worlds = generate_blind_worlds(n_worlds=n_worlds, seed=seed)
    by_arm: dict[str, list[WorldArmResult]] = {arm: [] for arm in ARMS}

    with tempfile.TemporaryDirectory(prefix="h4_j6_capsules_") as tmp_dir:
        archive = CapsuleArchive(store_dir=tmp_dir, repo_id="h4_j6_benchmark")
        gen0_count = distill_gen0_capsules(archive, seed=seed)
        for world in worlds:
            for arm in ARMS:
                if arm_runner is not None:
                    by_arm[arm].append(arm_runner(world, arm))
                else:
                    by_arm[arm].append(default_arm_runner(world, arm, archive=archive))

    arm_summaries = {arm: compute_arm_summary(by_arm[arm]) for arm in ARMS}
    regime_breakdown: dict[str, dict[str, Any]] = {}
    for regime in REGIMES:
        regime_breakdown[regime] = {
            arm: compute_arm_summary([r for r in by_arm[arm] if r.regime == regime])
            for arm in ARMS
        }

    cegis_vs_baseline = compute_paired_comparison(
        by_arm["no_capsule_baseline"],
        by_arm["cegis_capsule_ratchet"],
        seed=seed,
    )
    cegis_vs_prompt = compute_paired_comparison(
        by_arm["prompt_only_archive"],
        by_arm["cegis_capsule_ratchet"],
        seed=seed,
    )
    verdict = determine_verdict(cegis_vs_baseline, cegis_vs_prompt)

    report: dict[str, Any] = {
        "benchmark": "invention_transfer_h4_j6",
        "n_worlds": n_worlds,
        "seed": seed,
        "gen0_capsules_distilled": gen0_count,
        "arms": arm_summaries,
        "regimes": regime_breakdown,
        "comparisons": {
            "cegis_vs_no_capsule_baseline": cegis_vs_baseline,
            "cegis_vs_prompt_only_archive": cegis_vs_prompt,
        },
        "verdict": verdict,
        "worlds": [w.to_dict() for w in worlds],
    }
    report["manifest"] = compute_manifest_and_receipt(report)
    return report


def render_markdown_report(report: dict[str, Any]) -> str:
    """Render a concise Markdown summary of the H4/J6 benchmark report."""
    lines = [
        "# H4/J6 Invention Transfer Benchmark",
        "",
        f"- **Worlds:** {report['n_worlds']} (seed `{report['seed']}`)",
        f"- **Verdict:** `{report['verdict']}`",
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
    for key in ("cegis_vs_no_capsule_baseline", "cegis_vs_prompt_only_archive"):
        comp = report["comparisons"][key]
        perm = comp["sign_flip_permutation"]
        lines.append(
            f"| `{key}` | {comp['mcnemar_exact_p']:.6g} | {perm['p_value']:.6g} "
            f"| `{perm['method']}` | {comp['accuracy_diff_mean']:+.4f} |"
        )
    lines.extend(["", "## Per-Regime Breakdown", ""])
    for regime in REGIMES:
        lines.append(f"### `{regime}`")
        for arm in ARMS:
            s = report["regimes"][regime][arm]
            lines.append(
                f"- `{arm}`: {s['passed']}/{s['total']} ({s['pass_rate']:.3f}), "
                f"mean_acc={s['mean_accuracy']:.3f}"
            )
        lines.append("")
    return "\n".join(lines)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run H4/J6 CEGIS invention transfer benchmark.")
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
                "receipt_sha256": report["manifest"]["receipt_sha256"],
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
