"""Behavioral tests for internal DAG parallelization of run_blood_ci.{sh,ps1} and dynamic crate inventory."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CI_DIR = REPO_ROOT / "fractalpus-native" / "ci"
RUN_SH = CI_DIR / "run_blood_ci.sh"
RUN_PS1 = CI_DIR / "run_blood_ci.ps1"


def _find_bash() -> str | None:
    if os.name == "nt":
        for candidate in (
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files\Git\usr\bin\bash.exe",
        ):
            if Path(candidate).is_file():
                return candidate
    found = shutil.which("bash")
    if found and "system32" not in found.lower():
        return found
    return None


def _find_powershell() -> str | None:
    for name in ("powershell", "pwsh"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _write_synthetic_cli_package_blood(cli_dir: Path, dep_count: int) -> list[str]:
    cli_dir.mkdir(parents=True, exist_ok=True)
    deps = [f"crate_{i:02d}" for i in range(1, dep_count + 1)]
    lines = ["package {", '  name: "fractalpus_cli",', "  deps: {"]
    for dep in deps:
        lines.append(f'    {dep}: .Path {{ path: "../{dep}" }},')
    lines.append("  },")
    lines.append("}")
    (cli_dir / "package.blood").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return sorted(deps + ["cli"])


def test_run_blood_ci_sh_bash_3_2_compatibility_and_dynamic_crates() -> None:
    text = RUN_SH.read_text(encoding="utf-8")
    for forbidden in ("declare -A", "wait -n", "readarray", "mapfile"):
        assert forbidden not in text, f"Bash 4+ construct '{forbidden}' found in run_blood_ci.sh"
    assert "-ne 19" not in text, "Hardcoded '-ne 19' crate count pin found in run_blood_ci.sh"
    assert ". == 19" not in text, "Hardcoded '. == 19' jq crate count pin found in run_blood_ci.sh"
    assert "== 17" not in text, "Hardcoded '== 17' crate count pin found in run_blood_ci.sh"
    assert '"${CRATE_COUNT}" -lt 19' in text
    assert "$crate_count" in text

    bash = _find_bash()
    if bash is not None:
        proc = subprocess.run(
            [bash, "-n", str(RUN_SH)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"bash -n failed: {proc.stderr}"


def test_dynamic_crate_inventory_and_selftest_on_20_crate_fixture(tmp_path: Path) -> None:
    ps = _find_powershell()
    if ps is None:
        pytest.skip("powershell/pwsh not available")

    native_dir = tmp_path / "fractalpus-native"
    ci_dir = native_dir / "ci"
    ci_dir.mkdir(parents=True, exist_ok=True)
    script_copy = ci_dir / "run_blood_ci.ps1"
    shutil.copy2(RUN_PS1, script_copy)

    # 20 crates (19 path deps + cli) MUST pass both -CheckCrateInventoryOnly and -SelfTestJsonOnly
    _write_synthetic_cli_package_blood(native_dir / "cli", dep_count=19)

    inv_proc = subprocess.run(
        [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_copy), "-CheckCrateInventoryOnly"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert inv_proc.returncode == 0, f"stdout={inv_proc.stdout}\nstderr={inv_proc.stderr}"
    assert "20 crates" in inv_proc.stdout

    st_proc = subprocess.run(
        [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_copy), "-SelfTestJsonOnly"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert st_proc.returncode == 0, f"stdout={st_proc.stdout}\nstderr={st_proc.stderr}"
    assert "self-test passed" in st_proc.stdout.lower()

    # 18 crates (17 path deps + cli) MUST fail closed (< 19)
    _write_synthetic_cli_package_blood(native_dir / "cli", dep_count=17)
    bad_proc = subprocess.run(
        [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_copy), "-CheckCrateInventoryOnly"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert bad_proc.returncode != 0


def test_parallel_dag_execution_and_fail_closed_with_mock_blood(tmp_path: Path) -> None:
    ps = _find_powershell()
    if ps is None or os.name != "nt":
        pytest.skip("Windows PowerShell mock DAG test requires Windows")

    native_dir = tmp_path / "fractalpus-native"
    ci_dir = native_dir / "ci"
    ci_dir.mkdir(parents=True, exist_ok=True)
    script_copy = ci_dir / "run_blood_ci.ps1"
    shutil.copy2(RUN_PS1, script_copy)

    canonical_crates = _write_synthetic_cli_package_blood(native_dir / "cli", dep_count=19)
    expected_crates = {f"crate_{i:02d}" for i in range(1, 20)} | {"cli"}
    assert set(canonical_crates) == expected_crates

    (native_dir / "workspace.blood").write_text(
        'workspace {\n  members: ["cli"],\n}\n',
        encoding="utf-8",
    )
    for extra in ("extra_alpha", "extra_beta"):
        ed = native_dir / extra
        ed.mkdir(parents=True, exist_ok=True)
        (ed / "package.blood").write_text(f'package {{ name: "{extra}" }}\n', encoding="utf-8")

    # Mock neg_compile.ps1
    (ci_dir / "neg_compile.ps1").write_text(
        "if ($env:MOCK_FAIL_NEG -eq '1') { Write-Error 'forced neg failure'; exit 1 }\n"
        "Write-Host 'mock neg_compile passed'\n"
        "exit 0\n",
        encoding="utf-8",
    )

    # Mock FP_BLOOD_BIN backed by Python
    mock_py = tmp_path / "mock_blood.py"
    mock_body = """
import json, os, sys
from pathlib import Path

CRATES = __CRATES__
PY_EXE = __PY_EXE__
args = sys.argv[1:]
cmd = args[0] if args else ""
cwd_name = Path.cwd().name

if cmd == "pkg":
    print("mock pkg fetch ok")
    sys.exit(0)
if cmd == "check":
    if os.environ.get("MOCK_FAIL_EXTRA") == cwd_name:
        print(f"forced check failure in {cwd_name}", file=sys.stderr)
        sys.exit(1)
    print(f"mock check ok ({cwd_name})")
    sys.exit(0)
if cmd == "lint":
    print(json.dumps({"count": 0, "warnings": 0, "advice": 0, "findings": [], "diagnostics": []}))
    sys.exit(0)
if cmd == "test":
    if cwd_name == "fractalpus-native":
        print("ok listed=0 picked=840 executed=840 passed=840 failed=0 skipped=0 refused=0")
    else:
        print("ok listed=0 picked=15 executed=15 passed=15 failed=0 skipped=0 refused=0")
    sys.exit(0)
if cmd == "build":
    out_idx = args.index("-o") + 1
    out_path = Path(args[out_idx])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    stub_py = out_path.with_suffix(".py")
    stub_lines = [
        "import json, sys",
        f"CRATES = {CRATES!r}",
        "a = sys.argv[1:]",
        "if a == ['--version']: print('fractalpus-smartscripts 0.1.0')",
        "elif a == ['packs', 'list']: print(json.dumps({'ok': True, 'count': 1, 'packs': [{'id': 'p1'}]}))",
        "elif a == ['version', '--json']: print(json.dumps({'ok': True, 'unified': True, 'crates': len(CRATES), 'version': '0.1.0'}))",
        "elif a == ['self-test', '--json']: print(json.dumps({'ok': True, 'total': len(CRATES), 'passed': len(CRATES), 'crates': CRATES}))",
        "elif a == ['hooks', 'safety']:",
        "    raw = sys.stdin.read()",
        "    print(json.dumps({'decision': 'deny' if '--force' in raw else 'allow'}))",
        "else: sys.exit(2)",
    ]
    stub_py.write_text("\\n".join(stub_lines) + "\\n", encoding="utf-8")
    out_path.write_text(f'@echo off\\r\\n"{PY_EXE}" "{stub_py}" %*\\r\\n', encoding="utf-8")
    print(f"mock built {out_path}")
    sys.exit(0)
sys.exit(1)
"""
    mock_py.write_text(
        mock_body.replace("__CRATES__", repr(canonical_crates)).replace("__PY_EXE__", repr(sys.executable)),
        encoding="utf-8",
    )
    mock_cmd = tmp_path / "mock_blood.cmd"
    mock_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{mock_py}" %*\r\n', encoding="utf-8")

    gh_env = tmp_path / "github_env.txt"
    env = dict(os.environ)
    env["FP_BLOOD_BIN"] = str(mock_cmd)
    env["FP_BLOOD_DB_ROOT"] = str(tmp_path / "db")
    env["FP_UNIFIED_BIN_OUT"] = str(tmp_path / "out" / "fractalpus-native.cmd")
    env["FP_SMARTSCRIPTS_BIN_OUT"] = str(tmp_path / "out" / "fractalpus-smartscripts.cmd")
    env["RUNNER_TEMP"] = str(tmp_path / "runner_tmp")
    env["GITHUB_ENV"] = str(gh_env)
    (tmp_path / "runner_tmp").mkdir(parents=True, exist_ok=True)

    # 1. Green parallel DAG run (840 workspace + 15 + 15 extras = 870 tests, 20 crates)
    ok_proc = subprocess.run(
        [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_copy)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert ok_proc.returncode == 0, f"stdout={ok_proc.stdout}\nstderr={ok_proc.stderr}"
    env_text = gh_env.read_text(encoding="utf-8")
    assert "FP_TEST_COUNT_TOTAL=870" in env_text
    assert "FP_CRATE_COUNT=20" in env_text

    # 2. Fail-closed propagation when one parallel extra package fails
    fail_env = dict(env)
    fail_env["MOCK_FAIL_EXTRA"] = "extra_beta"
    fail_proc = subprocess.run(
        [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_copy)],
        capture_output=True,
        text=True,
        env=fail_env,
        timeout=60,
        check=False,
    )
    assert fail_proc.returncode != 0
    assert "extra_beta" in (fail_proc.stdout + fail_proc.stderr)
