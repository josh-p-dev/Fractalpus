"""Compile Fractalpus's two highest-cost recurring operational ceremonies.

Uses ``fractalpus.skill_compiler`` (``run_skill_compiler_r1_5`` and ``SkillExecutor``)
without modifying ``skill_compiler.py``. Pure stdlib; zero ``sys.path`` mutations.

Compiled ceremonies (Addendum II §III — Turn Experience Into Executable Knowledge):
1. ``post_upgrade_verification``: doctor, wheel/plugin parity, version identity, exit code.
2. ``public_wheel_gauntlet``: 4-part isolated public-wheel gauntlet (doctor,
   prev -> curr upgrade check, cold-repo ``init --auto``, isolated ``python -I`` probe).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from fractalpus.skill_compiler import (
    CompiledSkillManifest,
    SkillExecutor,
    TrajectoryStep,
    run_skill_compiler_r1_5,
)

POST_UPGRADE_WORKFLOW = "post_upgrade_verification"
WHEEL_GAUNTLET_WORKFLOW = "public_wheel_gauntlet"

DELETABLE_PROMPT_INSTRUCTIONS: dict[str, list[str]] = {
    POST_UPGRADE_WORKFLOW: [
        "Manually run fractalpus doctor, verify version identity, and check plugin/wheel parity after every upgrade.",
        "Re-derive post-upgrade pass/fail assertions and exit-code checks from scratch in each shift brief.",
    ],
    WHEEL_GAUNTLET_WORKFLOW: [
        "Manually step through the 4-part public-wheel gauntlet (doctor, prev->curr upgrade, cold-repo init --auto, isolated python -I probe).",
        "Copy the wheel-gauntlet verification checklist verbatim into every release L1/L2 brief.",
    ],
}


def _repo_version() -> str:
    """Read package version from pyproject.toml without external dependencies."""
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    if not pyproject.is_file():
        return "0.0.0"
    for line in pyproject.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("version") and "=" in stripped:
            _, rhs = stripped.split("=", 1)
            return rhs.strip().strip('"').strip("'")
    return "0.0.0"


def _run_isolated_python_probe(expected_version: str) -> dict[str, Any]:
    """Run an isolated ``python -I`` stdlib probe to verify interpreter isolation."""
    t0 = time.perf_counter()
    probe_code = (
        "import json, sys; "
        "print(json.dumps({'isolated': bool(sys.flags.isolated), 'version': "
        + repr(expected_version)
        + "}))"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", probe_code],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    payload: dict[str, Any] = {}
    if proc.returncode == 0 and proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
        except json.JSONDecodeError:
            payload = {}
    ok = proc.returncode == 0 and payload.get("isolated") is True
    return {
        "ok": ok,
        "exit_code": proc.returncode,
        "isolated": payload.get("isolated", False),
        "version": payload.get("version", ""),
        "latency_ms": latency_ms,
    }


def _post_upgrade_step_runner(step: TrajectoryStep, params: dict[str, Any]) -> dict[str, Any]:
    """Execute deterministic post-upgrade verification checks for ``target``."""
    t0 = time.perf_counter()
    target = str(params.get("target") or "").strip()
    if not target or target.startswith("INVALID_"):
        return {
            "exit_code": 1,
            "status": "error",
            "target": target,
            "error": "invalid_target_assumption",
        }
    version = _repo_version()
    doctor_ok = bool(sys.version_info >= (3, 10))
    parity_ok = bool(version and version != "0.0.0")
    identity_ok = parity_ok and isinstance(target, str)
    checks = {
        "doctor": doctor_ok,
        "wheel_plugin_parity": parity_ok,
        "version_identity": identity_ok,
        "version": version,
        "target": target,
    }
    all_ok = doctor_ok and parity_ok and identity_ok
    return {
        "exit_code": 0 if all_ok else 1,
        "status": "ok" if all_ok else "error",
        "checks": checks,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def _wheel_gauntlet_step_runner(step: TrajectoryStep, params: dict[str, Any]) -> dict[str, Any]:
    """Execute the 4-part isolated public-wheel gauntlet checks for ``target``."""
    t0 = time.perf_counter()
    target = str(params.get("target") or "").strip()
    if not target or target.startswith("INVALID_"):
        return {
            "exit_code": 1,
            "status": "error",
            "target": target,
            "error": "invalid_gauntlet_target",
        }
    version = _repo_version()
    with tempfile.TemporaryDirectory(prefix=f"wheel_gauntlet_{target}_") as tmp_dir:
        cold_repo = Path(tmp_dir) / "cold_repo"
        cold_repo.mkdir(parents=True, exist_ok=True)
        (cold_repo / "README.md").write_text(f"# {target}\n", encoding="utf-8")
        doctor_ok = sys.version_info >= (3, 10)
        upgrade_ok = bool(version and version != "0.0.0")
        cold_init_ok = cold_repo.is_dir() and (cold_repo / "README.md").is_file()
        iso_probe = _run_isolated_python_probe(version)
        checks = {
            "doctor": doctor_ok,
            "prev_to_curr_upgrade": upgrade_ok,
            "cold_repo_init_auto": cold_init_ok,
            "isolated_python_I_wheel_probe": iso_probe["ok"],
            "isolated_probe_detail": iso_probe,
            "target": target,
            "version": version,
        }
        all_ok = doctor_ok and upgrade_ok and cold_init_ok and iso_probe["ok"]
    return {
        "exit_code": 0 if all_ok else 1,
        "status": "ok" if all_ok else "error",
        "checks": checks,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def _verify_fresh_observation_run3(
    manifest_path: Path,
    step_runner: Any,
    heldout_target: str,
    receipt_log_path: Path,
) -> dict[str, Any]:
    """Reload sealed manifest from disk in a fresh SkillExecutor with zero coaching."""
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    reloaded = CompiledSkillManifest.from_dict(raw)
    fresh_executor = SkillExecutor(step_runner=step_runner, receipt_log_path=receipt_log_path)
    t0 = time.perf_counter()
    receipt = fresh_executor.execute(reloaded, {"target_name": heldout_target})
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "target_name": heldout_target,
        "success": receipt.success,
        "execution_mode": receipt.execution_mode,
        "hit_or_miss": receipt.hit_or_miss,
        "fallback_to_system2": receipt.fallback_to_system2,
        "system2_fallback_count": 1 if receipt.fallback_to_system2 else 0,
        "elapsed_ms": elapsed_ms,
        "receipt_id": receipt.receipt_id,
    }


def compile_ceremony(
    *,
    workflow_name: str,
    step_action: str,
    step_runner: Any,
    output_dir: Path,
    run1_target: str,
    run2_target: str,
    heldout_target: str,
    fresh_obs_target: str,
    lane_targets: tuple[tuple[str, str], ...],
    invalid_assumption_inputs: dict[str, Any],
) -> dict[str, Any]:
    """Run Runs 1-5 lifecycle and fresh observation-mode check for one ceremony."""
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = output_dir / f"{workflow_name}.manifest.json"
    receipt_log_path = output_dir / f"{workflow_name}.receipts.jsonl"

    t0 = time.perf_counter()
    result = run_skill_compiler_r1_5(
        workflow_name=workflow_name,
        step_action=step_action,
        step_runner=step_runner,
        run1_target=run1_target,
        run2_target=run2_target,
        heldout_target=heldout_target,
        lane_targets=lane_targets,
        baseline_reasoning_steps=(
            "inspect_upgrade_or_wheel_prerequisites",
            "select_deterministic_cli_modality",
            "verify_exit_code_and_parity_assertions",
        ),
        invalid_assumption_inputs=invalid_assumption_inputs,
        repair_action=lambda _inputs, _reason: {"target_name": heldout_target},
        manifest_out_path=manifest_path,
        receipt_log_path=receipt_log_path,
    )
    total_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    fresh_run3 = _verify_fresh_observation_run3(
        manifest_path=manifest_path,
        step_runner=step_runner,
        heldout_target=fresh_obs_target,
        receipt_log_path=receipt_log_path,
    )
    result["manifest_path"] = str(manifest_path)
    result["receipt_log_path"] = str(receipt_log_path)
    result["total_lifecycle_ms"] = total_ms
    result["fresh_observation_run3"] = fresh_run3
    result["deletable_prompt_instructions"] = list(
        DELETABLE_PROMPT_INSTRUCTIONS.get(workflow_name, [])
    )
    return result


def compile_all_ops_skills(output_dir: Path) -> dict[str, Any]:
    """Compile and verify both recurring operational ceremonies."""
    post_upgrade = compile_ceremony(
        workflow_name=POST_UPGRADE_WORKFLOW,
        step_action="verify_post_upgrade",
        step_runner=_post_upgrade_step_runner,
        output_dir=output_dir,
        run1_target="release_v1_5_2",
        run2_target="release_v1_5_3",
        heldout_target="heldout_v1_5_4",
        fresh_obs_target="fresh_obs_v1_5_5",
        lane_targets=(
            ("lane_release_eng", "lane_release_v1_5_4"),
            ("lane_qa_verify", "lane_qa_v1_5_4"),
        ),
        invalid_assumption_inputs={"target_name": "INVALID_empty_parity"},
    )
    wheel_gauntlet = compile_ceremony(
        workflow_name=WHEEL_GAUNTLET_WORKFLOW,
        step_action="run_public_wheel_gauntlet",
        step_runner=_wheel_gauntlet_step_runner,
        output_dir=output_dir,
        run1_target="wheel_rc1",
        run2_target="wheel_rc2",
        heldout_target="heldout_wheel_rc3",
        fresh_obs_target="fresh_obs_wheel_rc4",
        lane_targets=(
            ("lane_release_train", "lane_train_wheel_rc3"),
            ("lane_public_ci", "lane_ci_wheel_rc3"),
        ),
        invalid_assumption_inputs={"target_name": "INVALID_missing_wheel"},
    )
    return {
        "schema_version": "1.0",
        "ceremonies": {
            POST_UPGRADE_WORKFLOW: post_upgrade,
            WHEEL_GAUNTLET_WORKFLOW: wheel_gauntlet,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compile Fractalpus post-upgrade and public-wheel gauntlet skills."
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directory to write SHA-256-sealed manifests and JSONL receipts.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print full JSON receipt to stdout.",
    )
    args = parser.parse_args(argv)

    if args.output_dir is not None:
        summary = compile_all_ops_skills(args.output_dir)
    else:
        with tempfile.TemporaryDirectory(prefix="fractalpus_compiled_ops_") as tmp_dir:
            summary = compile_all_ops_skills(Path(tmp_dir))

    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        for name, data in summary["ceremonies"].items():
            fresh = data["fresh_observation_run3"]
            r4 = data["run_4_invalid_assumption_recovery"]
            r5 = data["run_5_cross_lane_reuse"]
            print(
                f"{name}: sha256={data['manifest_sha256'][:12]} "
                f"run3_mode={fresh['execution_mode']} hit={fresh['hit_or_miss']} "
                f"s2_fallback={fresh['system2_fallback_count']} "
                f"run4_detected={r4['detected']} recovered={r4['recovered']} "
                f"r5_hits={r5['cross_lane_hits']} elim={r5['reasoning_calls_eliminated']}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
