"""Real subprocess cold-start tests for ``scripts/org_bus.py`` lazy dispatch (RSI-2C #9662)."""

from __future__ import annotations

import importlib.util
import pathlib
import subprocess
import sys
import time

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
ORG_BUS_SCRIPT = REPO_ROOT / "scripts" / "org_bus.py"


def _load_org_bus():
    spec = importlib.util.spec_from_file_location("_test_rsi2c_org_bus", str(ORG_BUS_SCRIPT))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_retire_help_isolated_subprocess_fast() -> None:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-I", str(ORG_BUS_SCRIPT), "retire", "--help"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert proc.returncode == 0, proc.stderr
    assert "usage: org_bus.py retire" in proc.stdout
    for flag in ("--conversation-id", "--slot", "--archive", "--recursive"):
        assert flag in proc.stdout
    # Baseline hung >45,000ms (TimeoutExpired); lazy dispatch must stay well under 10s.
    assert elapsed_ms < 10_000.0, f"retire --help took {elapsed_ms:.1f}ms"


def test_status_help_isolated_subprocess_fast() -> None:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-I", str(ORG_BUS_SCRIPT), "status", "--help"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert proc.returncode == 0, proc.stderr
    assert "usage: org_bus.py status" in proc.stdout
    assert elapsed_ms < 10_000.0, f"status --help took {elapsed_ms:.1f}ms"


def test_unknown_subcommand_falls_back_cleanly() -> None:
    proc = subprocess.run(
        [sys.executable, "-I", str(ORG_BUS_SCRIPT), "not-a-real-subcommand-rsi2c"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode != 0
    assert "invalid choice" in proc.stderr


def test_extract_cli_subcommand() -> None:
    mod = _load_org_bus()
    assert mod._extract_cli_subcommand([]) is None
    assert mod._extract_cli_subcommand(["--help"]) is None
    assert mod._extract_cli_subcommand(["-h"]) is None
    assert mod._extract_cli_subcommand(["--self-test"]) is None
    assert mod._extract_cli_subcommand(["retire", "--help"]) == "retire"
    assert mod._extract_cli_subcommand(["status", "--json"]) == "status"
    assert mod._extract_cli_subcommand(["retire", "--self-test"]) is None
