"""Executable Null-Work Counterexample Gate for SmartScriptRuntime.

Runs 5 adversarial null-work specimens against a real (or injected)
SmartScriptRuntime in isolated temporary directories and returns a
``FalsificationDiff`` asserting zero ``effective`` ledger events,
zero ``tokens_saved_est`` / ``baseline_tokens_saved``, and zero
``total_runs`` on ``dry_run``.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
import hashlib
import inspect
import json
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

from fractalpus.epistemic.arrival_tablets import FalsificationDiff, TabletVerdict
from fractalpus.smartscripts._primitives import SkillCondition
from fractalpus.smartscripts.compiler import SmartScriptManifest, SmartScriptStep
from fractalpus.smartscripts.runtime import SmartScriptRuntime

_PROBE_ID = "T-PROBE-NULL-WORK"
_PROBE_ASSUMPTION = (
    "null-work and dry-run SmartScript executions never earn effective events, "
    "tokens_saved > 0, or dry_run total_runs > 0"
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


def _count_effective_events(ledger_path: Path) -> int:
    if not ledger_path.is_file():
        return 0
    count = 0
    for line in ledger_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("state") == "effective":
            count += 1
    return count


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
    """Return the 5 adversarial null-work specimens.

    Each tuple is ``(specimen_name, steps_or_none_for_missing, inputs, dry_run)``.
    """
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
            [
                SmartScriptStep(
                    step_index=0,
                    step_kind="shell",
                    modality="cli",
                    action="skipped_step",
                    params={"argv": [sys.executable, "-c", "print('should_not_run')"]},
                    when=SkillCondition(
                        name="skip_guard",
                        field_path="inputs.mode",
                        operator="equals",
                        expected="run",
                    ),
                    avg_tokens_used=250,
                )
            ],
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
            "missing_skill",
            None,
            {},
            False,
        ),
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

        effective_events = _count_effective_events(ledger_path)
        if effective_events > 0:
            evidence.append(
                f"{name}: emitted {effective_events} 'effective' event(s) in capability_ledger.jsonl"
            )

        tokens_saved_est = int(getattr(receipt, "tokens_saved_est", 0) or 0)
        if tokens_saved_est != 0:
            evidence.append(
                f"{name}: receipt.tokens_saved_est={tokens_saved_est} (expected 0)"
            )

        baseline_saved = int(getattr(receipt, "baseline_tokens_saved", 0) or 0)
        if baseline_saved != 0:
            evidence.append(
                f"{name}: receipt.baseline_tokens_saved={baseline_saved} (expected 0)"
            )

        if dry_run:
            stats = runtime.get_stats()
            total_runs = int(stats.get("total_runs", 0) or 0)
            if total_runs != 0:
                evidence.append(
                    f"{name}: dry_run recorded get_stats()['total_runs']={total_runs} (expected 0)"
                )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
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


def probe_custom_runtime(
    runtime_factory: Callable[..., Any],
    *,
    work_dir: Path | str | None = None,
) -> FalsificationDiff:
    """Run all 5 adversarial null-work specimens against ``runtime_factory``."""
    if work_dir is not None:
        base = Path(work_dir)
        base.mkdir(parents=True, exist_ok=True)
        return _run_specimens(runtime_factory, base)

    with tempfile.TemporaryDirectory(prefix="null_work_probe_") as tmp:
        return _run_specimens(runtime_factory, Path(tmp))


def run_null_work_probe(work_dir: Path | str | None = None) -> FalsificationDiff:
    """Run the Null-Work Counterexample Gate against real ``SmartScriptRuntime``."""
    return probe_custom_runtime(_default_runtime_factory, work_dir=work_dir)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.epistemic.null_work_probe",
        description="Run the 5-specimen Null-Work Counterexample Gate.",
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
    args = _build_parser().parse_args(argv)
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
