"""SING-16A (#9765): Pure-Blood S0 theater_guard_s0 parity tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_DIR = REPO_ROOT / "fractalpus-native"
CLI_DIR = NATIVE_DIR / "cli"
TGS_DIR = NATIVE_DIR / "theater_guard_s0"
PY_GUARD = REPO_ROOT / "scripts" / "anti_theater_guard.py"


def _resolve_native_binary() -> Path | None:
    env_bin = os.environ.get("FRACTALPUS_NATIVE_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    exe = "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"
    candidates = [
        CLI_DIR / "target" / "release" / exe,
        NATIVE_DIR / "target" / "release" / exe,
        CLI_DIR / "target" / "debug" / exe,
        NATIVE_DIR / "target" / "debug" / exe,
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _run_native(native_bin: Path, args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(native_bin), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def _run_python_guard(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(PY_GUARD), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def _rule_set(findings: list[dict[str, object]]) -> set[str]:
    return {str(item.get("rule", "")) for item in findings}


def test_theater_guard_s0_registered_and_unsafe_free() -> None:
    workspace_text = (NATIVE_DIR / "workspace.blood").read_text(encoding="utf-8")
    cli_pkg_text = (CLI_DIR / "package.blood").read_text(encoding="utf-8")
    cli_health_text = (CLI_DIR / "health.blood").read_text(encoding="utf-8")
    cli_router_text = (CLI_DIR / "router.blood").read_text(encoding="utf-8")
    cli_main_text = (CLI_DIR / "main.blood").read_text(encoding="utf-8")
    pkg_text = (TGS_DIR / "package.blood").read_text(encoding="utf-8")
    scan_text = (TGS_DIR / "src" / "scan.blood").read_text(encoding="utf-8")
    main_text = (TGS_DIR / "src" / "main.blood").read_text(encoding="utf-8")

    assert '"theater_guard_s0"' in workspace_text
    assert 'name: "theater_guard_s0"' in cli_pkg_text
    assert '"theater_guard_s0"' in cli_health_text
    assert '"theater-guard"' in cli_health_text
    assert '"theater-guard"' in cli_router_text
    assert "theater_guard_s0.run_cli_args" in cli_main_text
    assert "smoke_theater_guard_s0" in cli_main_text
    assert "allow_ffi" not in pkg_text
    assert "std.Unsafe" not in scan_text
    assert "extern " not in scan_text
    assert "std.Unsafe" not in main_text
    assert "extern " not in main_text


def test_theater_guard_version_help_and_health(tmp_path: Path) -> None:
    native_bin = _resolve_native_binary()
    if native_bin is None:
        pytest.skip("fractalpus-native binary not built yet")

    p_ver = _run_native(native_bin, ["theater-guard", "--version"], cwd=tmp_path)
    assert p_ver.returncode == 0
    assert "theater_guard_s0" in p_ver.stdout

    p_help = _run_native(native_bin, ["theater-guard", "--help"], cwd=tmp_path)
    assert p_help.returncode == 0
    assert "--strict" in p_help.stdout

    p_health = _run_native(native_bin, ["theater-guard", "health"], cwd=tmp_path)
    assert p_health.returncode == 0
    hdata = json.loads(p_health.stdout)
    assert hdata["ok"] is True
    assert hdata["engine"] == "theater_guard_s0"
    assert hdata["unsafe_free"] is True


def test_theater_guard_parity_clean_fixture(tmp_path: Path) -> None:
    native_bin = _resolve_native_binary()
    if native_bin is None:
        pytest.skip("fractalpus-native binary not built yet")

    scripts_dir = tmp_path / "scripts"
    tests_dir = tmp_path / "tests"
    scripts_dir.mkdir(parents=True)
    tests_dir.mkdir(parents=True)

    (scripts_dir / "clean_mod.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (scripts_dir / "guarded_loader.py").write_text(
        "import importlib.util, sys\n"
        "def load_mod(path):\n"
        "    if 'm' in sys.modules:\n"
        "        return sys.modules['m']\n"
        "    spec = importlib.util.spec_from_file_location('m', path)\n"
        "    sys.modules['m'] = spec\n"
        "    return spec\n",
        encoding="utf-8",
    )
    (scripts_dir / "init_metrics.py").write_text(
        "def default_state():\n"
        '    return {"ok": False, "focus_theft_events": 0, "focus_theft_verified": False}\n',
        encoding="utf-8",
    )
    (tests_dir / "test_behavior.py").write_text(
        "def test_add():\n    assert 1 + 2 == 3\n",
        encoding="utf-8",
    )

    py_proc = _run_python_guard(
        ["--repo-root", str(tmp_path), "--json", "--strict", "--skip-organ-wiring", "--no-cache"],
        cwd=tmp_path,
    )
    nat_proc = _run_native(
        native_bin,
        ["theater-guard", "--repo-root", str(tmp_path), "--json", "--strict"],
        cwd=tmp_path,
    )

    assert py_proc.returncode == 0, py_proc.stderr
    assert nat_proc.returncode == 0, nat_proc.stderr
    py_data = json.loads(py_proc.stdout)
    nat_data = json.loads(nat_proc.stdout)

    assert py_data["finding_count"] == 0
    assert nat_data["ok"] is True
    assert nat_data["engine"] == "theater_guard_s0"
    assert nat_data["violations_count"] == 0
    assert nat_data["files_scanned"] == 4
    assert nat_data["findings"] == []


def test_theater_guard_parity_violating_fixtures(tmp_path: Path) -> None:
    native_bin = _resolve_native_binary()
    if native_bin is None:
        pytest.skip("fractalpus-native binary not built yet")

    scripts_dir = tmp_path / "scripts"
    tests_dir = tmp_path / "tests"
    scripts_dir.mkdir(parents=True)
    tests_dir.mkdir(parents=True)

    (scripts_dir / "clobber.py").write_text(
        "import importlib.util, sys\n"
        "def load_bad(path):\n"
        "    spec = importlib.util.spec_from_file_location('bad_mod', path)\n"
        "    sys.modules['bad_mod'] = spec\n"
        "    return spec\n",
        encoding="utf-8",
    )
    (scripts_dir / "ablation.py").write_text(
        "def run_ablation():\n"
        '    return {"passed": False, "score": 0.0}\n',
        encoding="utf-8",
    )
    (scripts_dir / "metrics.py").write_text(
        'RESULT = {"focus_theft_events": 0, "token_savings_pct": 100.0}\n',
        encoding="utf-8",
    )
    (tests_dir / "test_w7_cement.py").write_text(
        "import yaml\n"
        "def test_frozen():\n"
        '    path = ".github/workflows/ci.yml"\n'
        '    assert "pytest" in path\n'
        "    assert mod.__all__ == ['foo']\n",
        encoding="utf-8",
    )

    py_proc = _run_python_guard(
        ["--repo-root", str(tmp_path), "--json", "--strict", "--skip-organ-wiring", "--no-cache"],
        cwd=tmp_path,
    )
    nat_strict = _run_native(
        native_bin,
        ["theater-guard", "--repo-root", str(tmp_path), "--json", "--strict"],
        cwd=tmp_path,
    )
    nat_nonstrict = _run_native(
        native_bin,
        ["theater-guard", "--repo-root", str(tmp_path), "--json"],
        cwd=tmp_path,
    )

    assert py_proc.returncode == 1
    assert nat_strict.returncode == 1
    assert nat_nonstrict.returncode == 0

    py_data = json.loads(py_proc.stdout)
    nat_data = json.loads(nat_strict.stdout)

    expected_rules = {
        "sys_modules_clobber",
        "hardcoded_ablation_stub",
        "hardcoded_zero_safety_metric",
        "cement_wave_snapshot_name",
        "cement_workflow_yaml_grep",
        "cement_exact_registry_eq",
        "test_pyyaml_import",
    }
    assert expected_rules.issubset(_rule_set(py_data["findings"]))
    assert expected_rules.issubset(_rule_set(nat_data["findings"]))
    assert nat_data["ok"] is False
    assert nat_data["engine"] == "theater_guard_s0"
    assert nat_data["violations_count"] == len(nat_data["findings"])
    for item in nat_data["findings"]:
        assert {"rule", "file", "line", "message"}.issubset(item.keys())


def test_theater_guard_include_tests_and_explicit_paths(tmp_path: Path) -> None:
    native_bin = _resolve_native_binary()
    if native_bin is None:
        pytest.skip("fractalpus-native binary not built yet")

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir(parents=True)
    slop = tests_dir / "test_mock_slop.py"
    slop.write_text(
        "def test_echo():\n"
        "    mock.return_value = 42\n"
        "    assert result == 42\n"
        "    assert True\n",
        encoding="utf-8",
    )

    p_default = _run_native(
        native_bin,
        ["theater-guard", "--repo-root", str(tmp_path), "--paths", "tests/test_mock_slop.py", "--json", "--strict"],
        cwd=tmp_path,
    )
    assert p_default.returncode == 0
    d_default = json.loads(p_default.stdout)
    assert d_default["ok"] is True

    p_inc = _run_native(
        native_bin,
        [
            "theater-guard",
            "--repo-root",
            str(tmp_path),
            "--files",
            "tests/test_mock_slop.py",
            "--include-tests",
            "--json",
            "--strict",
        ],
        cwd=tmp_path,
    )
    assert p_inc.returncode == 1
    d_inc = json.loads(p_inc.stdout)
    rules = _rule_set(d_inc["findings"])
    assert "trivial_assert_true" in rules
    assert "mock_tautology" in rules


def test_theater_guard_native_latency_benchmark(tmp_path: Path) -> None:
    native_bin = _resolve_native_binary()
    if native_bin is None:
        pytest.skip("fractalpus-native binary not built yet")

    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir(parents=True)
    for idx in range(50):
        (scripts_dir / f"mod_{idx:03d}.py").write_text(
            f"def compute_{idx}(x: int) -> int:\n    return x + {idx}\n",
            encoding="utf-8",
        )

    _run_native(native_bin, ["theater-guard", "--repo-root", str(tmp_path), "--json"], cwd=tmp_path)
    t0 = time.perf_counter()
    nat_proc = _run_native(
        native_bin,
        ["theater-guard", "--repo-root", str(tmp_path), "--json", "--strict"],
        cwd=tmp_path,
    )
    nat_ms = (time.perf_counter() - t0) * 1000.0
    assert nat_proc.returncode == 0, nat_proc.stderr
    data = json.loads(nat_proc.stdout)
    assert data["files_scanned"] == 50
    assert data["ok"] is True
    assert nat_ms < 2000.0
