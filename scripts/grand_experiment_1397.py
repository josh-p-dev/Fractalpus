#!/usr/bin/env python3
"""Deterministic, zero-billable-API harness comparing two frozen git snapshots.

Compares Gen N (default ``962a6a2``) and Gen N+1 (default ``b7c7446``) across
five Wave II diagnostic modules under an equal per-task budget without mutating
the repository.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any

SCHEMA_VERSION = "1.0"

WAVE_II_MODULES: tuple[str, ...] = (
    "scripts/ci_failure_triage.py",
    "scripts/graveyard_recall.py",
    "fractalpus/holdout_gate.py",
    "scripts/prompt_retirement_audit.py",
    "scripts/scar_to_bench_compiler.py",
)

TASK_SPECS: tuple[tuple[str, str], ...] = (
    ("ci_failure_triage", "scripts/ci_failure_triage.py"),
    ("graveyard_recall", "scripts/graveyard_recall.py"),
    ("holdout_gate", "fractalpus/holdout_gate.py"),
    ("prompt_retirement", "scripts/prompt_retirement_audit.py"),
    ("scar_bench", "scripts/scar_to_bench_compiler.py"),
)


def _git_rev_parse(repo_root: Path, ref: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", ref],
        capture_output=True,
        text=True,
        check=True,
        timeout=15.0,
    )
    return proc.stdout.strip()


def _git_show_bytes(repo_root: Path, commit: str, relpath: str) -> bytes | None:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{commit}:{relpath}"],
        capture_output=True,
        timeout=15.0,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def _extract_snapshot(
    repo_root: Path,
    commit: str,
    dest_dir: Path,
) -> dict[str, bool]:
    presence: dict[str, bool] = {}
    for relpath in WAVE_II_MODULES:
        raw = _git_show_bytes(repo_root, commit, relpath)
        if raw is None:
            presence[relpath] = False
            continue
        target = dest_dir / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        presence[relpath] = True
    return presence


def _missing_result() -> dict[str, Any]:
    return {
        "score": 0.0,
        "passed": False,
        "latency_ms": 0.0,
        "mode": "missing",
        "notes": "module absent in snapshot",
    }


def _error_result(latency_ms: float, note: str) -> dict[str, Any]:
    return {
        "score": 0.0,
        "passed": False,
        "latency_ms": round(latency_ms, 3),
        "mode": "error",
        "notes": note[:240],
    }


def _ok_result(latency_ms: float, note: str) -> dict[str, Any]:
    return {
        "score": 1.0,
        "passed": True,
        "latency_ms": round(latency_ms, 3),
        "mode": "executed",
        "notes": note[:240],
    }


def _run_subprocess(
    cmd: list[str],
    *,
    timeout_sec: float,
    input_text: str | None = None,
    cwd: Path | None = None,
) -> tuple[subprocess.CompletedProcess[str] | None, float, str | None]:
    start = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            cwd=str(cwd) if cwd is not None else None,
        )
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return proc, elapsed_ms, None
    except subprocess.TimeoutExpired:
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return None, elapsed_ms, f"timeout after {timeout_sec:.1f}s"
    except OSError as exc:
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return None, elapsed_ms, f"os error: {exc}"


def _run_ci_failure_triage(snapshot_dir: Path, timeout_sec: float) -> dict[str, Any]:
    script = snapshot_dir / "scripts/ci_failure_triage.py"
    if not script.is_file():
        return _missing_result()

    sample_log = (
        "FAILED tests/test_x.py:12 - ModuleNotFoundError: No module named 'foo'\n"
    )
    proc, latency_ms, err = _run_subprocess(
        [sys.executable, str(script), "--stdin", "--format", "json"],
        timeout_sec=timeout_sec,
        input_text=sample_log,
        cwd=snapshot_dir,
    )
    if err is not None or proc is None:
        return _error_result(latency_ms, err or "no process result")
    if proc.returncode != 0:
        return _error_result(
            latency_ms,
            f"exit={proc.returncode} stderr={proc.stderr.strip()}",
        )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return _error_result(latency_ms, f"invalid json: {exc}")
    failure_class = payload.get("failure_class")
    if failure_class != "module_not_found":
        return _error_result(
            latency_ms,
            f"unexpected failure_class={failure_class!r}",
        )
    return _ok_result(latency_ms, f"classified as {failure_class}")


def _run_graveyard_recall(
    snapshot_dir: Path,
    work_dir: Path,
    timeout_sec: float,
) -> dict[str, Any]:
    script = snapshot_dir / "scripts/graveyard_recall.py"
    if not script.is_file():
        return _missing_result()

    ops_dir = work_dir / "graveyard_case" / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    graveyard_file = ops_dir / "graveyard.jsonl"
    entry = {
        "id": "scar-synth-001",
        "title": "Synthetic import failure scar",
        "summary": "Module foo was missing during test collection.",
        "paths": ["scripts/demo.py"],
        "tags": ["synthetic", "import"],
        "status": "dead_end",
        "receipt": "pytest exit 1",
    }
    graveyard_file.write_text(json.dumps(entry) + "\n", encoding="utf-8")

    proc, latency_ms, err = _run_subprocess(
        [
            sys.executable,
            str(script),
            "--repo-root",
            str(work_dir / "graveyard_case"),
            "--graveyard-path",
            str(graveyard_file),
            "--json",
        ],
        timeout_sec=timeout_sec,
        cwd=snapshot_dir,
    )
    if err is not None or proc is None:
        return _error_result(latency_ms, err or "no process result")
    if proc.returncode != 0:
        return _error_result(
            latency_ms,
            f"exit={proc.returncode} stderr={proc.stderr.strip()}",
        )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return _error_result(latency_ms, f"invalid json: {exc}")
    if not isinstance(payload, dict):
        return _error_result(latency_ms, "expected JSON object output")
    return _ok_result(latency_ms, "recalled synthetic graveyard scar")


def _run_holdout_gate(
    snapshot_dir: Path,
    work_dir: Path,
    timeout_sec: float,
) -> dict[str, Any]:
    module_path = snapshot_dir / "fractalpus/holdout_gate.py"
    if not module_path.is_file():
        return _missing_result()

    case_dir = work_dir / "holdout_case"
    case_dir.mkdir(parents=True, exist_ok=True)
    holdout_file = case_dir / "synthetic_holdout.json"
    holdout_data = [
        {
            "id": "task-1",
            "prompt": "synthetic task",
            "expected_behavior": "secret rubric",
        }
    ]
    holdout_file.write_text(json.dumps(holdout_data), encoding="utf-8")

    probe_code = (
        "import importlib.util, json, pathlib, sys\n"
        "mod_path = pathlib.Path(sys.argv[1])\n"
        "holdout_path = pathlib.Path(sys.argv[2])\n"
        "spec = importlib.util.spec_from_file_location('holdout_gate_probe', mod_path)\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "sys.modules['holdout_gate_probe'] = mod\n"
        "spec.loader.exec_module(mod)\n"
        "leak_fields = mod.FORBIDDEN_LEAK_FIELDS\n"
        "sha = mod.compute_holdout_sha256(holdout_path)\n"
        "sanitized = mod.sanitize_tasks_for_candidate(json.loads(holdout_path.read_text(encoding='utf-8')))\n"
        "leaked = any(k in item for item in sanitized for k in leak_fields)\n"
        "print(json.dumps({'sha256': sha, 'leak_fields_count': len(leak_fields), 'leaked': leaked}))\n"
    )
    proc, latency_ms, err = _run_subprocess(
        [sys.executable, "-c", probe_code, str(module_path), str(holdout_file)],
        timeout_sec=timeout_sec,
        cwd=snapshot_dir,
    )
    if err is not None or proc is None:
        return _error_result(latency_ms, err or "no process result")
    if proc.returncode != 0:
        return _error_result(
            latency_ms,
            f"exit={proc.returncode} stderr={proc.stderr.strip()}",
        )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return _error_result(latency_ms, f"invalid json: {exc}")
    sha = payload.get("sha256", "")
    if payload.get("leaked") is not False or len(sha) != 64:
        return _error_result(latency_ms, f"unexpected holdout probe payload={payload}")
    return _ok_result(latency_ms, f"sha256={sha[:12]}... leak_stripped=True")


def _run_prompt_retirement(
    snapshot_dir: Path,
    work_dir: Path,
    timeout_sec: float,
) -> dict[str, Any]:
    script = snapshot_dir / "scripts/prompt_retirement_audit.py"
    if not script.is_file():
        return _missing_result()

    case_dir = work_dir / "prompt_case"
    tests_dir = case_dir / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    (case_dir / "AGENTS.md").write_text(
        "# Rules\n\n- Always verify `demo_guard` in `tests/test_demo.py` before merging.\n",
        encoding="utf-8",
    )
    (tests_dir / "test_demo.py").write_text(
        "def test_demo_guard():\n    assert True\n",
        encoding="utf-8",
    )

    proc, latency_ms, err = _run_subprocess(
        [
            sys.executable,
            str(script),
            "--repo-root",
            str(case_dir),
            "--format",
            "json",
        ],
        timeout_sec=timeout_sec,
        cwd=snapshot_dir,
    )
    if err is not None or proc is None:
        return _error_result(latency_ms, err or "no process result")
    if proc.returncode != 0:
        return _error_result(
            latency_ms,
            f"exit={proc.returncode} stderr={proc.stderr.strip()}",
        )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return _error_result(latency_ms, f"invalid json: {exc}")
    if not isinstance(payload, dict):
        return _error_result(latency_ms, "expected JSON object output")
    return _ok_result(latency_ms, "audited synthetic AGENTS.md read-only")


def _run_scar_bench(
    snapshot_dir: Path,
    work_dir: Path,
    timeout_sec: float,
) -> dict[str, Any]:
    script = snapshot_dir / "scripts/scar_to_bench_compiler.py"
    if not script.is_file():
        return _missing_result()

    case_dir = work_dir / "scar_case"
    stubs_dir = case_dir / "stubs"
    bench_out = case_dir / "draft_bench.json"
    case_dir.mkdir(parents=True, exist_ok=True)
    scar_file = case_dir / "scars.json"
    scar_payload = [
        {
            "id": "scar-p0-001",
            "status": "open",
            "severity": "P0",
            "title": "Synthetic P0 open scar",
            "counterexample": "missing validation",
            "expected_behavior": "reject invalid payload",
            "category": "validation",
            "affected_paths": ["scripts/demo.py"],
        }
    ]
    scar_file.write_text(json.dumps(scar_payload), encoding="utf-8")

    proc, latency_ms, err = _run_subprocess(
        [
            sys.executable,
            str(script),
            "--input",
            str(scar_file),
            "--stubs-dir",
            str(stubs_dir),
            "--bench-out",
            str(bench_out),
            "--dry-run",
        ],
        timeout_sec=timeout_sec,
        cwd=snapshot_dir,
    )
    if err is not None or proc is None:
        return _error_result(latency_ms, err or "no process result")
    if proc.returncode != 0:
        return _error_result(
            latency_ms,
            f"exit={proc.returncode} stderr={proc.stderr.strip()}",
        )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return _error_result(latency_ms, f"invalid json: {exc}")
    if payload.get("count") != 1:
        return _error_result(latency_ms, f"expected count=1, got {payload.get('count')!r}")
    return _ok_result(latency_ms, "compiled 1 synthetic P0 scar (dry-run)")


def _run_task(
    task_id: str,
    snapshot_dir: Path,
    work_dir: Path,
    timeout_sec: float,
) -> dict[str, Any]:
    if task_id == "ci_failure_triage":
        return _run_ci_failure_triage(snapshot_dir, timeout_sec)
    if task_id == "graveyard_recall":
        return _run_graveyard_recall(snapshot_dir, work_dir, timeout_sec)
    if task_id == "holdout_gate":
        return _run_holdout_gate(snapshot_dir, work_dir, timeout_sec)
    if task_id == "prompt_retirement":
        return _run_prompt_retirement(snapshot_dir, work_dir, timeout_sec)
    if task_id == "scar_bench":
        return _run_scar_bench(snapshot_dir, work_dir, timeout_sec)
    raise ValueError(f"Unknown task_id: {task_id}")


def classify_curve(
    gen_n_score: float,
    gen_n1_score: float,
    structural_gains: int,
    delta_threshold: float = 0.1,
) -> tuple[str, str]:
    """Classify the generation-over-generation capability curve."""
    delta = round(gen_n1_score - gen_n_score, 6)
    if delta >= delta_threshold and structural_gains >= 1:
        return (
            "accelerating",
            f"Gen N+1 improved by {delta:+.3f} (>= {delta_threshold:.3f}) with "
            f"{structural_gains} structural module gain(s).",
        )
    if delta <= -delta_threshold:
        return (
            "regressing",
            f"Gen N+1 regressed by {delta:+.3f} (<= -{delta_threshold:.3f}).",
        )
    if abs(delta) < delta_threshold:
        return (
            "plateauing",
            f"Delta {delta:+.3f} is within +/-{delta_threshold:.3f}.",
        )
    return (
        "inconclusive",
        f"Delta {delta:+.3f} with {structural_gains} structural gain(s) did not "
        "meet acceleration criteria.",
    )


def run_experiment(
    repo_root: Path,
    gen_n_ref: str = "962a6a2",
    gen_n1_ref: str = "b7c7446",
    timeout_sec: float = 15.0,
    ablate_discovery: str | None = None,
    evidence_mode: str = "simulated",
) -> dict[str, Any]:
    """Run the frozen Gen N vs Gen N+1 comparison in temporary directories."""
    valid_task_ids = {task_id for task_id, _ in TASK_SPECS}
    if ablate_discovery is not None and ablate_discovery not in valid_task_ids:
        raise ValueError(
            f"Invalid ablate_discovery={ablate_discovery!r}; "
            f"expected one of {sorted(valid_task_ids)}"
        )
    if evidence_mode not in {"simulated", "live"}:
        raise ValueError(
            f"Invalid evidence_mode={evidence_mode!r}; expected 'simulated' or 'live'"
        )

    repo_root = Path(repo_root).resolve()
    gen_n_commit = _git_rev_parse(repo_root, gen_n_ref)
    gen_n1_commit = _git_rev_parse(repo_root, gen_n1_ref)

    with tempfile.TemporaryDirectory(prefix="grand_exp_1397_") as tmp_str:
        tmp_root = Path(tmp_str)
        gen_n_dir = tmp_root / "gen_n"
        gen_n1_dir = tmp_root / "gen_n1"
        work_n_dir = tmp_root / "work_n"
        work_n1_dir = tmp_root / "work_n1"
        for d in (gen_n_dir, gen_n1_dir, work_n_dir, work_n1_dir):
            d.mkdir(parents=True, exist_ok=True)

        gen_n_presence = _extract_snapshot(repo_root, gen_n_commit, gen_n_dir)
        gen_n1_presence = _extract_snapshot(repo_root, gen_n1_commit, gen_n1_dir)

        module_presence_diff: dict[str, dict[str, bool]] = {
            relpath: {
                "gen_n_present": gen_n_presence[relpath],
                "gen_n1_present": gen_n1_presence[relpath],
            }
            for relpath in WAVE_II_MODULES
        }
        structural_gain_count = sum(
            1
            for row in module_presence_diff.values()
            if (not row["gen_n_present"]) and row["gen_n1_present"]
        )

        per_task_results: list[dict[str, Any]] = []
        for task_id, module_path in TASK_SPECS:
            res_n = _run_task(task_id, gen_n_dir, work_n_dir, timeout_sec)
            if ablate_discovery == task_id:
                target_module = gen_n1_dir / module_path
                if target_module.exists():
                    target_module.unlink()
                res_n1 = dict(_run_task(task_id, gen_n1_dir, work_n1_dir, timeout_sec))
                res_n1["mode"] = "ablated_executed"
                res_n1["removed_module"] = module_path
            else:
                res_n1 = _run_task(task_id, gen_n1_dir, work_n1_dir, timeout_sec)
            per_task_results.append(
                {
                    "task_id": task_id,
                    "module_path": module_path,
                    "gen_n": res_n,
                    "gen_n1": res_n1,
                }
            )

    executed_modes = {"executed", "ablated_executed"}
    any_real_execution = any(
        row["gen_n"].get("mode") in executed_modes
        or row["gen_n1"].get("mode") in executed_modes
        for row in per_task_results
    )
    if evidence_mode == "live" and not any_real_execution:
        raise ValueError(
            "Cannot claim evidence_mode='live' when no tasks actually executed"
        )

    task_count = len(TASK_SPECS)
    gen_n_passed = sum(1 for row in per_task_results if row["gen_n"]["passed"])
    gen_n1_passed = sum(1 for row in per_task_results if row["gen_n1"]["passed"])
    gen_n_failures = task_count - gen_n_passed
    gen_n1_failures = task_count - gen_n1_passed
    gen_n_score = round(
        sum(float(row["gen_n"]["score"]) for row in per_task_results) / task_count,
        6,
    )
    gen_n1_score = round(
        sum(float(row["gen_n1"]["score"]) for row in per_task_results) / task_count,
        6,
    )
    delta = round(gen_n1_score - gen_n_score, 6)
    capability_delta = round(gen_n1_score - gen_n_score, 4)
    gen_n_ms = round(
        sum(
            float(row["gen_n"]["latency_ms"])
            for row in per_task_results
            if row["gen_n"]["passed"]
        ),
        3,
    )
    gen_n1_ms = round(
        sum(
            float(row["gen_n1"]["latency_ms"])
            for row in per_task_results
            if row["gen_n1"]["passed"]
        ),
        3,
    )
    verdict, rationale = classify_curve(
        gen_n_score,
        gen_n1_score,
        structural_gain_count,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "evidence_mode": evidence_mode,
        "ablated_discovery": ablate_discovery,
        "gen_n_commit": gen_n_commit,
        "gen_n1_commit": gen_n1_commit,
        "module_presence_diff": module_presence_diff,
        "equal_budget": {
            "task_count": task_count,
            "timeout_sec_per_task": float(timeout_sec),
        },
        "verified_outcomes_per_usd": {
            "gen_n": None,
            "gen_n1": None,
            "note": "zero_api_simulated_usd_0",
        },
        "time_to_correct_result": {
            "gen_n_ms": gen_n_ms,
            "gen_n1_ms": gen_n1_ms,
        },
        "failures": {
            "gen_n": gen_n_failures,
            "gen_n1": gen_n1_failures,
        },
        "capability_delta": capability_delta,
        "cost_delta": 0.0,
        "failure_delta": gen_n1_failures - gen_n_failures,
        "per_task_results": per_task_results,
        "summary": {
            "gen_n_score": gen_n_score,
            "gen_n1_score": gen_n1_score,
            "delta": delta,
            "gen_n_passed": gen_n_passed,
            "gen_n1_passed": gen_n1_passed,
            "structural_gain_count": structural_gain_count,
        },
        "curve_verdict": verdict,
        "rationale": rationale,
        "limitations": [
            "Synthetic deterministic diagnostic tasks only; no live LLM or billable API calls.",
            "Measures presence and smoke execution of the 5 Wave II modules, not end-to-end PR throughput.",
            "Extracted single-file snapshots do not include sibling repository modules if a script adds them later.",
        ],
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare frozen Gen N vs Gen N+1 git snapshots across 5 Wave II modules."
    )
    parser.add_argument(
        "--json-out",
        required=True,
        type=Path,
        help="Path to write the output JSON report.",
    )
    parser.add_argument(
        "--gen-n-ref",
        default="962a6a2",
        help="Git ref for Gen N snapshot (default: 962a6a2).",
    )
    parser.add_argument(
        "--gen-n1-ref",
        default="b7c7446",
        help="Git ref for Gen N+1 snapshot (default: b7c7446).",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        type=Path,
        help="Repository root path (default: .).",
    )
    parser.add_argument(
        "--timeout-sec",
        default=15.0,
        type=float,
        help="Per-task timeout in seconds (default: 15.0).",
    )
    parser.add_argument(
        "--ablate-discovery",
        default=None,
        choices=[task_id for task_id, _ in TASK_SPECS],
        help="Disable/skip a specific Wave II module in the Gen N+1 snapshot.",
    )
    parser.add_argument(
        "--evidence-mode",
        default="simulated",
        choices=["simulated", "live"],
        help="Evidence mode label recorded in output JSON (default: simulated).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    report = run_experiment(
        args.repo_root,
        gen_n_ref=args.gen_n_ref,
        gen_n1_ref=args.gen_n1_ref,
        timeout_sec=args.timeout_sec,
        ablate_discovery=args.ablate_discovery,
        evidence_mode=args.evidence_mode,
    )
    args.json_out.parent.mkdir(parents=True, exist_ok=True)
    args.json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
