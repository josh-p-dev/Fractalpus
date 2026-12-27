from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import check_organ_wiring, config_loader  # noqa: E402

E2E_BUDGET_PS1 = REPO_ROOT / "fractalpus-native" / "ci" / "e2e_budget.ps1"
E2E_BUDGET_SH = REPO_ROOT / "fractalpus-native" / "ci" / "e2e_budget.sh"


def _find_powershell() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


def _find_bash() -> str | None:
    return shutil.which("bash")


@pytest.mark.parametrize("enforce_val", [None, "", "0", "false", "no"])
def test_e2e_budget_ps1_warm_advisory_by_default(tmp_path: Path, enforce_val: str | None) -> None:
    ps = _find_powershell()
    if ps is None:
        pytest.skip("powershell/pwsh not available")
    start_ms = int(time.time() * 1000) - 125_000
    summary = tmp_path / "summary.md"
    env = dict(os.environ)
    env["FP_JOB_START_MS"] = str(start_ms)
    env["FP_CACHE_MODE"] = "warm"
    env["FP_PHASE_SETUP_ELAPSED"] = "42.5"
    env["FP_PHASE_BLOOD_ELAPSED"] = "68.0"
    env["FP_TEST_COUNT_TOTAL"] = "965"
    env["FP_CRATE_COUNT"] = "16"
    env["GITHUB_STEP_SUMMARY"] = str(summary)
    if enforce_val is None:
        env.pop("FP_ENFORCE_E2E_BUDGET", None)
    else:
        env["FP_ENFORCE_E2E_BUDGET"] = enforce_val

    proc = subprocess.run(
        [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(E2E_BUDGET_PS1)],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "::warning::Warm-cache Blood CI E2E budget advisory:" in proc.stdout
    assert "setup=42.50s, blood=68.00s" in proc.stdout
    assert "::error::" not in proc.stdout
    assert "## Blood Native CI Summary (Windows)" in summary.read_text(encoding="utf-8")


@pytest.mark.parametrize("enforce_val", ["1", "true", "TRUE", "Yes", "on"])
def test_e2e_budget_ps1_warm_enforce_errors(tmp_path: Path, enforce_val: str) -> None:
    ps = _find_powershell()
    if ps is None:
        pytest.skip("powershell/pwsh not available")
    start_ms = int(time.time() * 1000) - 125_000
    summary = tmp_path / "summary.md"
    env = dict(os.environ)
    env["FP_JOB_START_MS"] = str(start_ms)
    env["FP_CACHE_MODE"] = "warm"
    env["FP_PHASE_SETUP_ELAPSED"] = "40"
    env["FP_PHASE_BLOOD_ELAPSED"] = "70"
    env["FP_ENFORCE_E2E_BUDGET"] = enforce_val
    env["GITHUB_STEP_SUMMARY"] = str(summary)

    proc = subprocess.run(
        [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(E2E_BUDGET_PS1)],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 1
    assert "::error::Warm-cache Blood CI E2E budget exceeded:" in proc.stdout
    assert "## Blood Native CI Summary (Windows)" in summary.read_text(encoding="utf-8")


def test_e2e_budget_sh_warm_advisory_and_enforce(tmp_path: Path) -> None:
    bash = _find_bash()
    if bash is None:
        pytest.skip("bash not available")
    if os.name == "nt" and "system32" in bash.lower():
        pytest.skip("WSL bash stub not usable without distro")

    start_epoch = int(time.time()) - 115
    summary = tmp_path / "summary.md"
    base_env = dict(os.environ)
    base_env["FP_JOB_START_EPOCH"] = str(start_epoch)
    base_env["FP_CACHE_MODE"] = "warm"
    base_env["FP_PHASE_SETUP_ELAPSED"] = "42"
    base_env["FP_PHASE_BLOOD_ELAPSED"] = "68"
    base_env["FP_TEST_COUNT_TOTAL"] = "965"
    base_env["FP_CRATE_COUNT"] = "16"
    base_env["GITHUB_STEP_SUMMARY"] = str(summary)
    base_env.pop("FP_ENFORCE_E2E_BUDGET", None)

    proc_adv = subprocess.run(
        [bash, str(E2E_BUDGET_SH)],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_adv.returncode == 0, proc_adv.stdout + proc_adv.stderr
    assert "::warning::Warm-cache Blood CI E2E budget advisory:" in proc_adv.stderr
    assert "setup=42s, blood=68s" in proc_adv.stderr
    assert "## Blood Native CI Telemetry" in summary.read_text(encoding="utf-8")

    env_enf = dict(base_env, FP_ENFORCE_E2E_BUDGET="1")
    proc_enf = subprocess.run(
        [bash, str(E2E_BUDGET_SH)],
        env=env_enf,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_enf.returncode == 1
    assert "::error::Warm-cache Blood CI E2E budget exceeded:" in proc_enf.stderr


def _write_min_blood_repo(root: Path, members: list[str], crates: dict[str, str]) -> None:
    native = root / "fractalpus-native"
    native.mkdir(parents=True, exist_ok=True)
    mem_str = ", ".join(f'"{m}"' for m in members)
    (native / "workspace.blood").write_text(f"workspace {{\n  members: [{mem_str}]\n}}\n", encoding="utf-8")
    for rel_dir, pkg_content in crates.items():
        cdir = native if rel_dir == "." else native / rel_dir
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "package.blood").write_text(pkg_content, encoding="utf-8")
        (cdir / "main.blood").write_text("pub fn ok() -> i32 { 0 }\n", encoding="utf-8")


def test_formal_verify_blood_crates_exempt_when_in_workspace_only(tmp_path: Path) -> None:
    cli_pkg = """package {
    name: "fractalpus_cli"
    deps: []
}
"""
    verify_in_ws_pkg = """package {
    name: "memory_verify"
    caps: []
    deps: [
        Dep { name: "verify", source: .Blood },
    ]
}
"""
    verify_outside_ws_pkg = """package {
    name: "orphan_verify"
    caps: []
    deps: [
        Dep { name: "verify", source: .Blood },
    ]
}
"""
    runtime_with_verify_unwired_pkg = """package {
    name: "runtime_with_verify"
    entry: "runtime_with_verify.main"
    deps: [
        Dep { name: "verify", source: .Blood },
    ]
}
"""
    regular_unwired_pkg = """package {
    name: "regular_unwired"
    deps: []
}
"""
    _write_min_blood_repo(
        tmp_path,
        members=["cli", "memory/verify", "runtime_with_verify", "regular_unwired"],
        crates={
            "cli": cli_pkg,
            "memory/verify": verify_in_ws_pkg,
            "orphan/verify": verify_outside_ws_pkg,
            "runtime_with_verify": runtime_with_verify_unwired_pkg,
            "regular_unwired": regular_unwired_pkg,
        },
    )

    blood = check_organ_wiring.discover_blood_workspace(tmp_path)
    assert blood["crates"]["memory/verify"]["is_formal_verify"] is True
    assert blood["crates"]["orphan/verify"]["is_formal_verify"] is True
    assert blood["crates"]["runtime_with_verify"]["is_formal_verify"] is False
    assert blood["crates"]["regular_unwired"]["is_formal_verify"] is False
    assert "memory/verify" in blood["consumed_crates"]
    assert "orphan/verify" not in blood["consumed_crates"]
    assert "runtime_with_verify" not in blood["consumed_crates"]

    report = check_organ_wiring.audit_organ_wiring(tmp_path, full_audit=True, emit_ledger=False)
    unwired_organs = {
        f["organ_id"] for f in report["findings"] if f["rule"] == "unwired_blood_crate"
    }
    memory_verify_findings = [
        f for f in report["findings"] if f.get("organ_id") == "native.memory_verify"
    ]
    assert memory_verify_findings == []
    assert "native.memory_verify" not in unwired_organs
    assert "native.orphan_verify" in unwired_organs
    assert "native.runtime_with_verify" in unwired_organs
    assert "native.regular_unwired" in unwired_organs


def test_shift_budgets_top_level_override_beats_inherited_by_level(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    user_cfg = tmp_path / "user.json"
    user_cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(user_cfg))

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"shift_budgets": {"red_steps": 47, "yellow_steps": 30}}),
        encoding="utf-8",
    )

    resolved_l0 = config_loader.resolve_shift_budgets(cwd=tmp_path, level="L0")
    assert resolved_l0["red_steps"] == 47.0
    assert resolved_l0["yellow_steps"] == 30.0

    # Explicit workspace by_level.L0.red_steps still beats top-level 47.
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "shift_budgets": {
                    "red_steps": 47,
                    "yellow_steps": 30,
                    "by_level": {"L0": {"red_steps": 123}},
                }
            }
        ),
        encoding="utf-8",
    )
    resolved_explicit = config_loader.resolve_shift_budgets(cwd=tmp_path, level="L0")
    assert resolved_explicit["red_steps"] == 123.0
    assert resolved_explicit["yellow_steps"] == 30.0
