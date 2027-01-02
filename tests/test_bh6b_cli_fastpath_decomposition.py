"""Behavioral tests for BH-6B (#9489) Strangler-Fig decomposition of cli_fastpath."""

from __future__ import annotations

import subprocess
import sys
import time

import pytest

from fractalpus import cli_fastpath, cli_fastpath_cells


def test_lazy_import_does_not_load_cells_or_heavy_modules() -> None:
    """Importing ``fractalpus.cli_fastpath`` must stay lean and lazy."""
    code = (
        "import sys; "
        "import fractalpus.cli_fastpath; "
        "loaded = [m for m in ("
        "'fractalpus.cli_fastpath_cells', 'argparse', 'sqlite3', 'matplotlib', 'PIL'"
        ") if m in sys.modules]; "
        "print(','.join(loaded))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == ""


def test_resolve_fastpath_attr_exposes_delegated_cells() -> None:
    """All extracted cell entry points remain resolvable on cli_fastpath."""
    expected = (
        "_parse_status_fast_args",
        "_fast_is_junction",
        "_fast_detect_install_mode",
        "_fast_read_link_target",
        "_fast_get_plugin_version",
        "_fast_resolve_role_overrides",
        "_fast_detect_legacy_plugins",
        "_handle_status_fast",
        "_add_hands_subparser",
        "_load_hands_bootstrap",
        "_parse_hands_status_fast_args",
        "_hands_is_policy_paused_or_blocked",
        "_hands_exit_code",
        "_handle_hands_status_fast",
        "_handle_hands",
        "_add_evolve_subparser",
        "_emit_json",
        "_load_json",
        "_count_json_or_jsonl",
        "_build_proposal_dict",
        "_handle_evolve",
    )
    for name in expected:
        assert callable(cli_fastpath.resolve_fastpath_attr(name))
        assert hasattr(cli_fastpath_cells, name)


@pytest.mark.parametrize(
    "argv",
    [
        ["--version"],
        ["status", "--help"],
        ["doctor", "--help"],
    ],
)
def test_fastpath_cold_dispatch_under_250ms(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    """Fast-path dispatch for --version, status --help, and doctor --help stays <250ms."""
    t0 = time.perf_counter()
    rc = cli_fastpath.try_fast_version_or_help(argv)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    out = capsys.readouterr().out
    assert elapsed_ms < 250.0, f"{argv} took {elapsed_ms:.1f}ms (>= 250ms)"
    if argv == ["--version"]:
        assert rc == 0
        assert out.strip()
    else:
        assert rc in (0, None)


def test_version_output_parity() -> None:
    """``--version`` via CLI subprocess matches ``resolve_version_fast()``."""
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", "--version"],
        capture_output=True,
        text=True,
        check=True,
    )
    expected_version = cli_fastpath.resolve_version_fast()
    assert proc.returncode == 0
    assert expected_version in proc.stdout.strip()


def test_cells_delegation_handles_status_args() -> None:
    """Wrapper delegates ``_parse_status_fast_args`` directly to cells module."""
    assert cli_fastpath._parse_status_fast_args(["--json"]) == (
        cli_fastpath_cells._parse_status_fast_args(["--json"])
    )
