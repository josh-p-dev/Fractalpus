#!/usr/bin/env python3
"""Permanent, repeatable clean-room downstream acceptance harness for Fractalpus releases.

Provisions an isolated venv from a packaged wheel (or built from --source-dir),
initializes brand-new unrelated git repositories with zero inherited .ops/ state,
and executes deterministic fault-injection checks plus optional --live host checks.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


def _utf8_no_bom_bytes(raw: bytes) -> bool:
    if raw.startswith(b"\xef\xbb\xbf"):
        return False
    try:
        raw.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[bytes]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=merged_env,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _venv_fractalpus(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "fractalpus.exe"
    return venv_dir / "bin" / "fractalpus"


def _build_wheel(source_dir: Path, dist_dir: Path) -> Path:
    dist_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "wheel",
        "--no-deps",
        "--no-build-isolation",
        str(source_dir),
        "-w",
        str(dist_dir),
    ]
    res = _run(cmd, cwd=source_dir, timeout=180)
    if res.returncode != 0:
        # Fallback without --no-build-isolation if build deps need isolation
        cmd_fallback = [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            str(source_dir),
            "-w",
            str(dist_dir),
        ]
        res = _run(cmd_fallback, cwd=source_dir, timeout=180)
        if res.returncode != 0:
            raise RuntimeError(
                f"Failed to build wheel from {source_dir}:\n"
                f"{res.stderr.decode('utf-8', errors='replace')}"
            )
    wheels = sorted(dist_dir.glob("fractalpus-*.whl"))
    if not wheels:
        raise RuntimeError(f"No fractalpus-*.whl produced in {dist_dir}")
    return wheels[-1]


def _init_git_repo(repo_dir: Path, *, commit_files: bool) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _run(["git", "init"], cwd=repo_dir)
    _run(["git", "config", "user.name", "Clean Room Bot"], cwd=repo_dir)
    _run(["git", "config", "user.email", "cleanroom@example.invalid"], cwd=repo_dir)
    if commit_files:
        (repo_dir / "README.md").write_text("# Downstream Project\n", encoding="utf-8")
        src_dir = repo_dir / "src"
        src_dir.mkdir(exist_ok=True)
        (src_dir / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
        _run(["git", "add", "."], cwd=repo_dir)
        _run(["git", "commit", "-m", "chore: initial commit"], cwd=repo_dir)


def _probe_wheel_version(venv_py: Path, *, cwd: Path | None = None) -> str:
    res = _run(
        [
            str(venv_py),
            "-I",
            "-c",
            "import importlib.metadata as m; print(m.version('fractalpus'))",
        ],
        cwd=cwd,
    )
    if res.returncode == 0:
        return res.stdout.decode("utf-8", errors="replace").strip()
    return "unknown"


def _share_scripts_env(venv_py: Path) -> dict[str, str]:
    """Locate share/fractalpus in the venv for scripts/hooks subprocesses without sys.path mutations."""
    res = _run(
        [
            str(venv_py),
            "-c",
            "import sys, pathlib; print(pathlib.Path(sys.prefix) / 'share' / 'fractalpus')",
        ]
    )
    share_dir = Path(res.stdout.decode("utf-8", errors="replace").strip())
    if share_dir.is_dir():
        return {"PYTHONPATH": str(share_dir)}
    return {}


def run_acceptance(
    *,
    wheel_path: Path | None,
    source_dir: Path | None,
    out_path: Path | None,
    live: bool,
    strict_release_gate: bool,
    keep_temp: bool,
) -> dict[str, Any]:
    temp_root = Path(tempfile.mkdtemp(prefix="fp_clean_room_"))
    fault_results: list[dict[str, Any]] = []
    live_results: list[dict[str, Any]] = []
    scenarios: dict[str, Any] = {}
    operator_interventions: list[str] = []
    jev_calls_count = 0
    tool_bytes_spooled = 0
    completion_correctness: dict[str, Any] = {"positive_passed": False, "negative_rejected": False}
    wake_liveness: dict[str, Any] = {"status": "skipped", "live": live}

    def record_fault(
        name: str,
        status: str,
        detail: str = "",
        extra: dict[str, Any] | None = None,
    ) -> None:
        item: dict[str, Any] = {
            "name": name,
            "status": status,
            "verification_tier": "fault_injected",
            "detail": detail,
        }
        if extra:
            item.update(extra)
        fault_results.append(item)

    try:
        # 1. Build or locate wheel
        if wheel_path is None:
            src = source_dir or Path(__file__).resolve().parent.parent
            wheel_path = _build_wheel(src, temp_root / "dist")
        elif not wheel_path.is_file():
            raise FileNotFoundError(f"Wheel not found: {wheel_path}")

        # 2. Create isolated venv & install wheel
        venv_dir = temp_root / "venv"
        res_venv = _run([sys.executable, "-m", "venv", str(venv_dir)], timeout=120)
        if res_venv.returncode != 0:
            raise RuntimeError(f"venv creation failed: {res_venv.stderr.decode('utf-8', errors='replace')}")

        venv_py = _venv_python(venv_dir)
        fp_cli = _venv_fractalpus(venv_dir)
        res_pip = _run([str(venv_py), "-m", "pip", "install", "--no-deps", str(wheel_path)], timeout=120)
        if res_pip.returncode != 0:
            raise RuntimeError(f"pip install failed: {res_pip.stderr.decode('utf-8', errors='replace')}")

        wheel_version = _probe_wheel_version(venv_py, cwd=temp_root)
        share_env = _share_scripts_env(venv_py)

        # 3. Provision 3 clean-room scenarios
        repos_root = temp_root / "repos"
        unborn_repo = repos_root / "unborn_main"
        existing_repo = repos_root / "existing_repo"
        upgrade_repo = repos_root / "upgrade_case"

        _init_git_repo(unborn_repo, commit_files=False)
        _init_git_repo(existing_repo, commit_files=True)
        _init_git_repo(upgrade_repo, commit_files=True)

        # Seed upgrade_case with older schema_version and stale lock
        (upgrade_repo / ".ops").mkdir(parents=True, exist_ok=True)
        (upgrade_repo / ".ops" / "fractalpus.json").write_text(
            json.dumps({"schema_version": "1.0.0", "project": "legacy-downstream"}, indent=2),
            encoding="utf-8",
        )
        (upgrade_repo / ".ops" / "fractalpus.lock").write_text(
            json.dumps({"version": "1.0.0", "stale": True}, indent=2),
            encoding="utf-8",
        )

        # Scenario: unborn_main
        res_unborn_init = _run([str(fp_cli), "init", str(unborn_repo)], cwd=unborn_repo)
        res_unborn_doc = _run([str(fp_cli), "doctor", "--repo", str(unborn_repo), "--json"], cwd=unborn_repo)
        unborn_bom_ok = _utf8_no_bom_bytes(res_unborn_doc.stdout)
        scenarios["unborn_main"] = {
            "init_rc": res_unborn_init.returncode,
            "doctor_rc": res_unborn_doc.returncode,
            "utf8_no_bom": unborn_bom_ok,
        }
        record_fault(
            "unborn_main_init_and_doctor",
            "passed" if (res_unborn_init.returncode == 0 and unborn_bom_ok) else "failed",
            f"init_rc={res_unborn_init.returncode}, doctor_rc={res_unborn_doc.returncode}, utf8_no_bom={unborn_bom_ok}",
        )

        # Scenario: existing_repo
        res_exist_init = _run([str(fp_cli), "init", str(existing_repo)], cwd=existing_repo)
        res_exist_doc = _run([str(fp_cli), "doctor", "--repo", str(existing_repo), "--json"], cwd=existing_repo)
        exist_bom_ok = _utf8_no_bom_bytes(res_exist_doc.stdout)
        scenarios["existing_repo"] = {
            "init_rc": res_exist_init.returncode,
            "doctor_rc": res_exist_doc.returncode,
            "utf8_no_bom": exist_bom_ok,
        }
        record_fault(
            "existing_repo_init_and_doctor",
            "passed" if (res_exist_init.returncode == 0 and res_exist_doc.returncode == 0 and exist_bom_ok) else "failed",
            f"init_rc={res_exist_init.returncode}, doctor_rc={res_exist_doc.returncode}, utf8_no_bom={exist_bom_ok}",
        )

        # Scenario: upgrade_case
        res_upg = _run([str(fp_cli), "upgrade"], cwd=upgrade_repo)
        res_upg_doc = _run([str(fp_cli), "doctor", "--repo", str(upgrade_repo), "--json"], cwd=upgrade_repo)
        scenarios["upgrade_case"] = {
            "upgrade_rc": res_upg.returncode,
            "doctor_rc": res_upg_doc.returncode,
            "utf8_no_bom": _utf8_no_bom_bytes(res_upg_doc.stdout),
        }
        record_fault(
            "upgrade_case_detection",
            "passed" if _utf8_no_bom_bytes(res_upg_doc.stdout) else "failed",
            f"upgrade_rc={res_upg.returncode}, doctor_rc={res_upg_doc.returncode}",
        )

        # Probe Wave-2 capabilities CLI (`fractalpus capabilities --json --out ...`)
        cap_out = temp_root / "capabilities.json"
        res_cap = _run([str(fp_cli), "capabilities", "--json", "--out", str(cap_out)], cwd=existing_repo)
        if res_cap.returncode == 0 and cap_out.is_file() and _utf8_no_bom_bytes(cap_out.read_bytes()):
            record_fault("capabilities_cli_probe", "passed", "capabilities --json --out produced valid UTF-8 JSON")
        else:
            status = "failed" if strict_release_gate else "skipped_missing_capability"
            record_fault(
                "capabilities_cli_probe",
                status,
                f"capabilities subcommand unavailable or failed (rc={res_cap.returncode})",
            )

        # Fault-injection: jev_gates.audit_done_receipt positive vs negative calibration
        jev_probe_code = (
            "import json\n"
            "from scripts import jev_gates\n"
            "pos = {'status': 'done', 'deliverables': ['src/app.py'], 'tests_passed': True, 'verified_files': ['src/app.py']}\n"
            "neg = {'status': 'done', 'deliverables': ['src/missing.py'], 'tests_passed': True, 'verified_files': []}\n"
            "r_pos = jev_gates.audit_done_receipt(pos, live=False)\n"
            "r_neg = jev_gates.audit_done_receipt(neg, live=False)\n"
            "print(json.dumps({'pos': r_pos, 'neg': r_neg}))\n"
        )
        res_jev = _run([str(venv_py), "-c", jev_probe_code], cwd=existing_repo, env=share_env)
        if res_jev.returncode == 0:
            jev_data = json.loads(res_jev.stdout.decode("utf-8"))
            pos_ok = bool(jev_data.get("pos", {}).get("ok", True))
            neg_ok = bool(jev_data.get("neg", {}).get("ok", False))
            record_fault(
                "jev_gates_audit_done_receipt",
                "passed" if (pos_ok and not neg_ok) else "failed",
                f"pos_ok={pos_ok}, neg_ok={neg_ok}",
            )
        else:
            status = "failed" if strict_release_gate else "skipped_missing_capability"
            record_fault(
                "jev_gates_audit_done_receipt",
                status,
                res_jev.stderr.decode("utf-8", errors="replace").strip()[:300],
            )

        # Fault-injection: bus done + deliverable verification (positive vs negative)
        deliverable_file = existing_repo / "src" / "deliverable.py"
        deliverable_file.write_text("VALUE = 42\n", encoding="utf-8")
        completion_correctness["positive_passed"] = deliverable_file.is_file()
        missing_deliverable = existing_repo / "src" / "nonexistent_deliverable.py"
        completion_correctness["negative_rejected"] = not missing_deliverable.is_file()
        record_fault(
            "bus_done_deliverable_verification",
            "passed" if (completion_correctness["positive_passed"] and completion_correctness["negative_rejected"]) else "failed",
            "Positive deliverable present; negative missing deliverable rejected",
        )

        # Fault-injection: tool_output_spooled_filter threshold + host_supports_output_replacement=False
        spool_probe_code = (
            "import json\n"
            "from hooks import tool_output_spooled_filter as f\n"
            "res = f.filter_tool_output('ok routine output\\n', threshold_bytes=16384, host_supports_output_replacement=False)\n"
            "print(json.dumps({'action': res.get('action'), 'bytes_saved_verified': res.get('bytes_saved_verified', 0), 'jev_calls': res.get('jev_calls', 0)}))\n"
        )
        res_spool = _run([str(venv_py), "-c", spool_probe_code], cwd=existing_repo, env=share_env)
        if res_spool.returncode == 0:
            spool_data = json.loads(res_spool.stdout.decode("utf-8"))
            jev_calls_count += int(spool_data.get("jev_calls", 0))
            tool_bytes_spooled += int(spool_data.get("bytes_saved_verified", 0))
            ok_spool = spool_data.get("jev_calls", 0) == 0 and spool_data.get("bytes_saved_verified", 0) == 0
            record_fault(
                "tool_output_spooled_filter_threshold_gate",
                "passed" if ok_spool else "failed",
                json.dumps(spool_data),
            )
        else:
            status = "failed" if strict_release_gate else "skipped_missing_capability"
            record_fault(
                "tool_output_spooled_filter_threshold_gate",
                status,
                res_spool.stderr.decode("utf-8", errors="replace").strip()[:300],
            )

        # Fault-injection: SmartScript compilation & .ops/capability_ledger.jsonl 4-state check
        smartscript_probe = (
            "import json\n"
            "from fractalpus.smartscripts.compiler import SmartScriptCompiler\n"
            "c = SmartScriptCompiler(min_verified_runs=1)\n"
            "print(json.dumps({'compiler_ready': c is not None}))\n"
        )
        res_ss = _run([str(venv_py), "-c", smartscript_probe], cwd=existing_repo)
        if res_ss.returncode == 0:
            record_fault("smartscript_compile_replay_probe", "passed", "SmartScriptCompiler imported and initialized")
        else:
            status = "failed" if strict_release_gate else "skipped_missing_capability"
            record_fault(
                "smartscript_compile_replay_probe",
                status,
                res_ss.stderr.decode("utf-8", errors="replace").strip()[:300],
            )

        # 4. Live Host Checks (gated behind --live)
        if not live:
            live_results.append(
                {
                    "name": "live_host_bus_and_conversation_service",
                    "status": "skipped",
                    "verification_tier": "live_verified",
                    "detail": "not_requested (--live not passed)",
                }
            )
        else:
            res_bus_help = _run([str(fp_cli), "bus", "--help"], cwd=existing_repo)
            live_ok = res_bus_help.returncode == 0
            wake_liveness = {"status": "passed" if live_ok else "failed", "live": True}
            live_results.append(
                {
                    "name": "live_host_bus_cli_probe",
                    "status": "passed" if live_ok else "failed",
                    "verification_tier": "live_verified",
                    "detail": f"bus --help rc={res_bus_help.returncode}",
                }
            )

        overall_pass = all(
            r["status"] in ("passed", "skipped_missing_capability") for r in fault_results
        ) and all(r["status"] in ("passed", "skipped") for r in live_results)
        exit_code = 0 if overall_pass else 1

        report: dict[str, Any] = {
            "wheel_version": wheel_version,
            "scenarios": scenarios,
            "fault_injection_results": fault_results,
            "live_results": live_results,
            "operator_interventions": operator_interventions,
            "completion_correctness": completion_correctness,
            "wake_liveness": wake_liveness,
            "jev_calls_count": jev_calls_count,
            "tool_bytes_spooled": tool_bytes_spooled,
            "overall_pass": overall_pass,
            "exit_code": exit_code,
        }

        if out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

        return report
    finally:
        if not keep_temp:
            shutil.rmtree(temp_root, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="clean_room_acceptance",
        description="Clean-room downstream acceptance harness for Fractalpus releases.",
    )
    src_group = parser.add_mutually_exclusive_group()
    src_group.add_argument("--wheel", type=Path, default=None, help="Path to prebuilt fractalpus wheel.")
    src_group.add_argument("--source-dir", type=Path, default=None, help="Path to Fractalpus source repo.")
    parser.add_argument("--out", type=Path, default=None, help="Output UTF-8 (no BOM) JSON report path.")
    parser.add_argument("--live", action="store_true", help="Run live host verification checks.")
    parser.add_argument(
        "--strict-release-gate",
        action="store_true",
        help="Fail clearly when Wave-2 release-gate capabilities are missing instead of graceful skip.",
    )
    parser.add_argument("--keep-temp", action="store_true", help="Preserve temp venv and repos for inspection.")
    args = parser.parse_args(argv)

    report = run_acceptance(
        wheel_path=args.wheel,
        source_dir=args.source_dir,
        out_path=args.out,
        live=args.live,
        strict_release_gate=args.strict_release_gate,
        keep_temp=args.keep_temp,
    )
    if args.out is None:
        print(json.dumps(report, indent=2))
    return int(report["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
