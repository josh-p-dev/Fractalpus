"""Behavioral tests for DN-3 #8595: release_train de-shadowing and train_autopilot Strangler-Fig."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.release_train import compat_shim

REPO_ROOT = Path(__file__).resolve().parent.parent
RELEASE_TRAIN_FACADE = REPO_ROOT / "fractalpus" / "release_train.py"
COMPAT_SHIM = REPO_ROOT / "fractalpus" / "release_train" / "compat_shim.py"
TRAIN_AUTOPILOT = REPO_ROOT / "fractalpus" / "train_autopilot.py"

LEGACY_SYMBOLS = (
    "ReleaseState",
    "ReleaseTrainConfig",
    "ReleaseTrainController",
    "build_dry_run_plan",
    "build_parser",
    "main",
    "validate_semver",
    "verify_native_blood_release_manifest",
)


def _run_python(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def test_release_train_py_is_thin_compat_facade() -> None:
    assert RELEASE_TRAIN_FACADE.is_file()
    assert COMPAT_SHIM.is_file()
    lines = RELEASE_TRAIN_FACADE.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 80, f"Expected <= 80 LOC facade, got {len(lines)}"
    source = "\n".join(lines)
    assert "compat_shim" in source
    assert "spec_from_file_location" in source


def test_package_and_compat_shim_imports_clean() -> None:
    symbol_checks = "\n".join(
        f"assert getattr(rt, '{sym}') is getattr(shim, '{sym}'), 'mismatch for {sym}'"
        for sym in LEGACY_SYMBOLS
    )
    code = f"""
import fractalpus.release_train as rt
import fractalpus.release_train.compat_shim as shim
{symbol_checks}
assert callable(rt.build_dry_run_plan)
assert callable(rt.main)
assert rt.validate_semver("1.2.3")
print("OK")
"""
    proc = _run_python(code)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert proc.stdout.strip() == "OK"


def test_direct_spec_from_file_location_load() -> None:
    code = f"""
import importlib.util
import sys
from pathlib import Path

path = Path(r"{RELEASE_TRAIN_FACADE}")
spec = importlib.util.spec_from_file_location("fractalpus._rt_direct_test", path)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules["fractalpus._rt_direct_test"] = mod
spec.loader.exec_module(mod)
for sym in {LEGACY_SYMBOLS!r}:
    assert hasattr(mod, sym), f"missing {{sym}}"
assert hasattr(mod, "_COMPAT_SHIM")
print("OK")
"""
    proc = _run_python(code)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert proc.stdout.strip() == "OK"


def test_train_autopilot_loc_reduced_and_symbols_intact() -> None:
    assert TRAIN_AUTOPILOT.is_file()
    loc = len(TRAIN_AUTOPILOT.read_text(encoding="utf-8").splitlines())
    assert loc < 3134, f"Expected train_autopilot.py LOC < 3134 baseline, got {loc}"
    code = """
import fractalpus.train_autopilot as ta
for sym in (
    "AutopilotEngine",
    "CommandResult",
    "TrainGraph",
    "drain_prs",
    "bisect_coupled_batch",
    "build_speculative_stack",
    "diagnose_failed_pr",
    "main",
):
    assert hasattr(ta, sym), f"missing {sym}"
assert callable(ta.drain_prs)
assert callable(ta.main)
print("OK")
"""
    proc = _run_python(code)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert proc.stdout.strip() == "OK"


def test_live_cli_entrypoint_with_compat_shim(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = cli_main(["--help"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "usage:" in captured.out.lower()
    assert compat_shim.validate_semver("1.2.3") == "1.2.3"
    plan = compat_shim.build_dry_run_plan(
        compat_shim.ReleaseTrainConfig(version="1.2.3")
    )
    assert isinstance(plan, dict)
    assert plan.get("version") == "1.2.3"
