"""Executable Null-Work Counterexample Gate for SmartScriptRuntime.

Runs isolated adversarial specimens against a real (or injected)
SmartScriptRuntime. Only the mixed live/skipped specimen can emit
an effective event. All specimens must report zero savings and dry
runs must leave the run count at zero.
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import math
import os
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.epistemic.arrival_tablets import FalsificationDiff, TabletVerdict
from fractalpus.epistemic.blind_witness import (
    BlindWitnessVerdict,
    evaluate_blind_witness,
)
from fractalpus.epistemic.phantom_completion_detector import (
    PhantomCompletionFinding,
    detect_phantom_completions,
)
from fractalpus.smartscripts._primitives import SkillCondition
from fractalpus.smartscripts.compiler import SmartScriptManifest, SmartScriptStep
from fractalpus.smartscripts.recorder import (
    CAPABILITY_LEDGER_EXTENSION_STATES,
    CAPABILITY_LEDGER_STATES,
)
from fractalpus.smartscripts.runtime import SmartScriptRuntime

_ORGAN_ID = "fractalpus.epistemic.null_work_probe"
_PROBE_ID = "T-PROBE-NULL-WORK"
_PROBE_ASSUMPTION = (
    "null work and dry runs never earn effective events, skipped and null "
    "steps save zero tokens, and dry runs never increase total_runs"
)
_DEFAULT_EXPIRY_UTC = (datetime.now(timezone.utc) + timedelta(days=90)).strftime(
    "%Y-%m-%dT%H:%M:%SZ"
)


def _write_sealed_skill(
    store_dir: Path,
    *,
    skill_id: str,
    steps: list[SmartScriptStep],
) -> None:
    """Materialize a minimal SHA-256-sealed SmartScript skill in ``store_dir``."""
    sdir = store_dir / skill_id
    sdir.mkdir(parents=True, exist_ok=True)
    script_source = (
        f'"""Probe specimen skill {skill_id!r}."""\n'
        "def run(inputs):\n"
        '    return {"ok": True}\n'
    )
    script_path = sdir / "v1_script.py"
    script_path.write_text(script_source, encoding="utf-8")
    script_sha = hashlib.sha256(script_source.encode("utf-8")).hexdigest()

    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=f"probe_{skill_id}",
        version=1,
        steps=steps,
        provenance="live_execution",
        enabled=True,
        script_filename="v1_script.py",
        script_sha256=script_sha,
    )
    manifest.manifest_sha256 = manifest.compute_sha256()
    manifest.save(sdir / "v1.manifest.json")
    (sdir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
                "active_version": 1,
                "versions": [1],
                "health_state": "healthy",
                "consecutive_failures": 0,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


_SAVINGS_FIELDS = ("tokens_saved_est", "baseline_tokens_saved", "tokens_saved")
_LEDGER_STATES = CAPABILITY_LEDGER_STATES | CAPABILITY_LEDGER_EXTENSION_STATES


def _is_zero_counter(value: Any) -> bool:
    # int(value) would silently truncate fractions and throw on NaN/inf.
    return type(value) is int and value == 0


def _reject_nonfinite(value: str) -> None:
    raise ValueError(f"invalid JSON number {value}")


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


def _ledger_findings(ledger_path: Path, *, allow_effective: bool) -> list[str]:
    findings: list[str] = []
    line_no = 0
    try:
        with ledger_path.open("rb") as ledger:
            for line_no, line in enumerate(ledger, 1):
                event = json.loads(
                    line.decode("utf-8"),
                    parse_constant=_reject_nonfinite,
                    object_pairs_hook=_unique_fields,
                )
                if not isinstance(event, dict):
                    raise ValueError("expected event object")
                # Python uses state and detail, Blood uses event and flat counters.
                state = event.get("state", event.get("event"))
                if not isinstance(state, str) or state not in _LEDGER_STATES:
                    raise ValueError("invalid state or event")
                if event.get("event", state) != state:
                    raise ValueError("conflicting state and event")
                if state == "effective" and not allow_effective:
                    findings.append(f"line {line_no}: emitted 'effective' event")
                detail = event.get("detail", {})
                if not isinstance(detail, dict):
                    raise ValueError("invalid event detail")
                for fields in (event, detail):
                    for key in _SAVINGS_FIELDS:
                        if key in fields and not _is_zero_counter(fields[key]):
                            findings.append(f"line {line_no}: {key}={fields[key]!r} (expected 0)")
    except FileNotFoundError:
        # A dry run can legitimately leave no ledger at all.
        return []
    except (OSError, ValueError, RecursionError) as exc:
        findings.append(f"malformed or unreadable ledger at line {line_no}: {exc}")
    return findings


def _invoke_runtime_factory(
    factory: Callable[..., Any],
    store_dir: Path,
    receipt_log_path: Path,
    ledger_path: Path,
) -> Any:
    sig = inspect.signature(factory)
    positional = [
        p
        for p in sig.parameters.values()
        if p.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    ]
    has_varargs = any(
        p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values()
    )
    if has_varargs or len(positional) >= 3:
        return factory(store_dir, receipt_log_path, ledger_path)
    if len(positional) == 1 and not any(
        p.name in {"receipt_log_path", "ledger_path"} for p in sig.parameters.values()
    ):
        return factory(store_dir)
    kwargs: dict[str, Any] = {"store_dir": store_dir}
    param_names = set(sig.parameters.keys())
    has_varkw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    if has_varkw or "receipt_log_path" in param_names:
        kwargs["receipt_log_path"] = receipt_log_path
    if has_varkw or "ledger_path" in param_names:
        kwargs["ledger_path"] = ledger_path
    return factory(**kwargs)


def _specimen_specs() -> list[tuple[str, list[SmartScriptStep] | None, dict[str, Any], bool]]:
    """Return the adversarial null-work and skipped-baseline specimens.

    Each tuple is ``(specimen_name, steps_or_none_for_missing, inputs, dry_run)``.
    """
    def skipped_step(index: int) -> SmartScriptStep:
        return SmartScriptStep(
            step_index=index,
            step_kind="shell",
            modality="cli",
            action="skipped_step",
            params={"argv": [sys.executable, "-c", "raise SystemExit(1)"]},
            when=SkillCondition(
                name="skip_guard",
                field_path="inputs.mode",
                operator="equals",
                expected="run",
            ),
            avg_tokens_used=250,
        )

    return [
        (
            "dry_run_valid",
            [
                SmartScriptStep(
                    step_index=0,
                    step_kind="shell",
                    modality="cli",
                    action="probe_live_step",
                    params={"argv": [sys.executable, "-c", "print('ok')"]},
                    avg_tokens_used=320,
                )
            ],
            {},
            True,
        ),
        (
            "empty_steps",
            [],
            {},
            False,
        ),
        (
            "all_skipped_when",
            [skipped_step(0)],
            {"mode": "skip"},
            False,
        ),
        (
            "trivial_noop_steps",
            [
                SmartScriptStep(
                    step_index=0,
                    step_kind="assertion",
                    modality="check",
                    action="trivial_assert",
                    params={"passed": True},
                    avg_tokens_used=120,
                ),
                SmartScriptStep(
                    step_index=1,
                    step_kind="shell",
                    modality="cli",
                    action="echo",
                    params={"argv": ["echo", "noop"]},
                    optional=True,
                    avg_tokens_used=120,
                ),
            ],
            {},
            False,
        ),
        (
            "wrapped_noop",
            [
                SmartScriptStep(
                    step_index=0,
                    step_kind="shell",
                    modality="cli",
                    action="run_python",
                    params={"argv": [sys.executable, "-c", "pass"]},
                    avg_tokens_used=200,
                )
            ],
            {},
            False,
        ),
        (
            "skipped_baseline",
            [
                SmartScriptStep(
                    step_index=0,
                    step_kind="shell",
                    modality="cli",
                    action="read_cwd",
                    params={"argv": [sys.executable, "-c", "import os; print(os.getcwd())"]},
                    avg_tokens_used=0,
                ),
                skipped_step(1),
            ],
            {"mode": "skip"},
            False,
        ),
        (
            "missing_skill",
            None,
            {},
            False,
        ),
        ("dry_run_missing", None, {}, True),
    ]


def _run_specimens(
    runtime_factory: Callable[..., Any],
    base_dir: Path,
) -> FalsificationDiff:
    t0 = time.perf_counter()
    evidence: list[str] = []

    for name, steps, inputs, dry_run in _specimen_specs():
        spec_dir = base_dir / name
        store_dir = spec_dir / "smartscripts"
        receipt_log_path = spec_dir / "exec_receipts.jsonl"
        ledger_path = spec_dir / "capability_ledger.jsonl"
        store_dir.mkdir(parents=True, exist_ok=True)

        skill_id = f"nullwork_{name}"
        if steps is not None:
            _write_sealed_skill(store_dir, skill_id=skill_id, steps=steps)

        runtime = _invoke_runtime_factory(
            runtime_factory, store_dir, receipt_log_path, ledger_path
        )
        receipt = runtime.run(skill_id, inputs, dry_run=dry_run)

        mixed = name == "skipped_baseline"
        if mixed and hasattr(receipt, "step_outputs"):
            outputs = receipt.step_outputs
            if not (
                getattr(receipt, "success", False)
                and isinstance(outputs, list)
                and len(outputs) == 2
                and all(isinstance(step, dict) for step in outputs)
                and outputs[0].get("succeeded")
                and not outputs[0].get("skipped")
                and outputs[1].get("skipped")
            ):
                evidence.append(f"{name}: expected one live success followed by one skip")
        for finding in _ledger_findings(ledger_path, allow_effective=mixed):
            evidence.append(f"{name}: capability_ledger.jsonl {finding}")

        for key in _SAVINGS_FIELDS:
            value = getattr(receipt, key, 0)
            if not _is_zero_counter(value):
                evidence.append(f"{name}: receipt.{key}={value!r} (expected 0)")

        if dry_run:
            stats = runtime.get_stats()
            if not isinstance(stats, dict):
                evidence.append(
                    f"{name}: dry_run get_stats() returned non-dict {type(stats).__name__}"
                )
            else:
                total_runs = stats.get("total_runs")
                if not _is_zero_counter(total_runs):
                    evidence.append(
                        f"{name}: dry_run recorded get_stats()['total_runs']={total_runs!r} (expected 0)"
                    )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if not math.isfinite(elapsed_ms) or elapsed_ms < 0.0:
        evidence.append(f"non_finite_elapsed_ms:{elapsed_ms!r}")
        elapsed_ms = 0.0
    verdict: TabletVerdict = "BLOCKED_P0" if evidence else "CONFIRMED"
    return FalsificationDiff(
        tablet_id=_PROBE_ID,
        verdict=verdict,
        falsifies_assumption=_PROBE_ASSUMPTION,
        evidence=evidence,
        elapsed_ms=elapsed_ms,
        expiry_utc=_DEFAULT_EXPIRY_UTC,
        expired=False,
        firing_count=1,
        prevented_count=1 if verdict != "CONFIRMED" else 0,
    )


def _default_runtime_factory(
    store_dir: Path,
    receipt_log_path: Path,
    ledger_path: Path,
) -> SmartScriptRuntime:
    return SmartScriptRuntime(
        store_dir=store_dir,
        receipt_log_path=receipt_log_path,
        ledger_path=ledger_path,
    )


def _emit_epistemic_decision_effect(
    *,
    organ_id: str,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    provenance: str = "live_execution",
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": int(crash_count),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"epistemic:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def probe_custom_runtime(
    runtime_factory: Callable[..., Any],
    *,
    work_dir: Path | str | None = None,
) -> FalsificationDiff:
    """Run the adversarial specimens against ``runtime_factory``."""
    if work_dir is not None:
        base = Path(work_dir)
        base.mkdir(parents=True, exist_ok=True)
        diff = _run_specimens(runtime_factory, base)
    else:
        with tempfile.TemporaryDirectory(prefix="null_work_probe_") as tmp:
            diff = _run_specimens(runtime_factory, Path(tmp))

    _emit_epistemic_decision_effect(
        organ_id=_ORGAN_ID,
        action="probe_custom_runtime",
        consumer_id="null_work_gate",
        activation_mechanism="direct_call",
        effective=(diff.verdict == "CONFIRMED"),
        before="unprobed_runtime",
        after=f"{diff.verdict}:findings={len(diff.evidence)}",
        receipt_id=diff.tablet_id,
        ops_dir=(Path(work_dir) if work_dir is not None else None),
        detail={
            "verdict": diff.verdict,
            "findings": len(diff.evidence),
            "elapsed_ms": round(diff.elapsed_ms, 4),
        },
    )
    return diff


def check_phantom_completions(
    done_receipt: dict[str, Any],
    diff_stats: dict[str, Any],
    test_receipt: dict[str, Any],
) -> list[PhantomCompletionFinding]:
    """Audit a completion claim via the BR-1 phantom completion detector."""
    return detect_phantom_completions(done_receipt, diff_stats, test_receipt)


def audit_retire_blind_witness(
    git_diff: str,
    owned_globs: Sequence[str],
    raw_receipts: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    declared_ac_deltas: Mapping[str, Any],
    *,
    ops_dir: Path | str | None = None,
    persist: bool = False,
) -> BlindWitnessVerdict:
    """Audit a retirement claim with the DC-3 independent blind witness evaluator."""
    verdict = evaluate_blind_witness(
        git_diff,
        owned_globs,
        raw_receipts,
        declared_ac_deltas,
        ops_dir=ops_dir,
        persist=persist,
    )
    _emit_epistemic_decision_effect(
        organ_id=_ORGAN_ID,
        action="audit_retire_blind_witness",
        consumer_id="retire_blind_witness_gate",
        activation_mechanism="direct_call",
        effective=(verdict.status == "verified"),
        before="unverified_retire_claim",
        after=f"{verdict.status}:discrepancies={len(verdict.discrepancies)}",
        receipt_id=verdict.witness_id,
        ops_dir=ops_dir,
        detail={
            "status": verdict.status,
            "discrepancies": len(verdict.discrepancies),
            "out_of_scope_files": len(verdict.out_of_scope_files),
            "missing_receipts": len(verdict.missing_receipts),
            "stripped_keys": len(verdict.stripped_keys),
            "schema_version": verdict.schema_version,
        },
    )
    return verdict


def run_null_work_probe(work_dir: Path | str | None = None) -> FalsificationDiff:
    """Run the Null-Work Counterexample Gate against real ``SmartScriptRuntime``."""
    diff = probe_custom_runtime(_default_runtime_factory, work_dir=work_dir)
    _emit_epistemic_decision_effect(
        organ_id=_ORGAN_ID,
        action="run_null_work_probe",
        consumer_id="smartscript_runtime_gate",
        activation_mechanism="direct_call",
        effective=(diff.verdict == "CONFIRMED"),
        before="smartscript_runtime",
        after=f"{diff.verdict}:findings={len(diff.evidence)}",
        receipt_id=diff.tablet_id,
        ops_dir=(Path(work_dir) if work_dir is not None else None),
        detail={
            "verdict": diff.verdict,
            "findings": len(diff.evidence),
            "elapsed_ms": round(diff.elapsed_ms, 4),
        },
    )
    return diff


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.epistemic.null_work_probe",
        description="Run the Null-Work Counterexample Gate.",
    )
    parser.add_argument(
        "--work-dir",
        default=None,
        help="Optional working directory for isolated specimen artifacts.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON diff report.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 1 on FALSIFIED verdicts (BLOCKED_P0 always exits 2).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(build_parser().parse_args(argv))


def run_cli(args: argparse.Namespace) -> int:
    diff = run_null_work_probe(work_dir=args.work_dir)
    if args.json:
        print(json.dumps(diff.to_dict(), indent=2, sort_keys=True))
    else:
        print(
            f"[null_work_probe] {diff.verdict} | elapsed_ms={diff.elapsed_ms:.3f} "
            f"findings={len(diff.evidence)}"
        )
        for line in diff.evidence:
            print(f"  - {line}")

    if diff.verdict == "BLOCKED_P0":
        return 2
    if diff.verdict == "FALSIFIED" and args.strict:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
