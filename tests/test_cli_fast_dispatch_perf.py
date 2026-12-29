"""Behavioral and zero-eager-import tests for fractalpus.cli direct fast-path dispatch."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

_FAST_COMMANDS = ("board", "autopilot", "do", "projects")


def _run_fresh_cli_probe(argv: list[str]) -> tuple[int, str, str, dict[str, Any]]:
    """Run ``fractalpus.cli.main(argv)`` in a fresh Python subprocess and report loaded modules."""
    probe_code = (
        "import io, json, sys\n"
        "from contextlib import redirect_stdout, redirect_stderr\n"
        "import fractalpus.cli as cli\n"
        "out_buf, err_buf = io.StringIO(), io.StringIO()\n"
        "rc = 0\n"
        "with redirect_stdout(out_buf), redirect_stderr(err_buf):\n"
        "    try:\n"
        f"        rc = cli.main({argv!r})\n"
        "    except SystemExit as exc:\n"
        "        code = exc.code\n"
        "        rc = 0 if code is None else (int(code) if isinstance(code, int) else 1)\n"
        "payload = {\n"
        "    'rc': rc,\n"
        "    'stdout': out_buf.getvalue(),\n"
        "    'stderr': err_buf.getvalue(),\n"
        "    'doctor_caps_loaded': 'fractalpus.commands.cli_cells.doctor_caps_cell' in sys.modules,\n"
        "    'importlib_metadata_loaded': 'importlib.metadata' in sys.modules,\n"
        "    'fractalpus_cli_loaded': ('scripts.fractalpus_cli' in sys.modules or 'fractalpus_cli' in sys.modules),\n"
        "}\n"
        "print(json.dumps(payload))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", probe_code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Probe runner failed: stderr={proc.stderr!r}"
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    return int(data["rc"]), str(data["stdout"]), str(data["stderr"]), data


@pytest.mark.parametrize("subcmd", _FAST_COMMANDS)
def test_fast_dispatch_help_zero_eager_imports(subcmd: str) -> None:
    """Each fast-path command --help exits 0 with usage and avoids eager cli_cells / importlib.metadata."""
    rc, stdout, stderr, probe = _run_fresh_cli_probe([subcmd, "--help"])
    assert rc == 0, f"{subcmd} --help failed: rc={rc}, stderr={stderr!r}"
    assert "usage:" in stdout.lower(), f"Expected usage text for {subcmd} --help, got: {stdout!r}"
    assert not probe["doctor_caps_loaded"], f"doctor_caps_cell was eagerly loaded for {subcmd} --help"
    assert not probe["importlib_metadata_loaded"], f"importlib.metadata was eagerly loaded for {subcmd} --help"
    assert not probe["fractalpus_cli_loaded"], f"scripts/fractalpus_cli was eagerly loaded for {subcmd} --help"


@pytest.mark.parametrize("subcmd", _FAST_COMMANDS)
def test_fast_dispatch_unknown_flag_exits_nonzero(subcmd: str) -> None:
    """Unknown flags on fast-path commands exit with argparse error code 2 without eager imports."""
    rc, _stdout, stderr, probe = _run_fresh_cli_probe([subcmd, "--definitely-not-a-real-flag-xyz"])
    assert rc == 2, f"Expected exit code 2 for {subcmd} unknown flag, got {rc}"
    assert stderr.strip(), f"Expected error message on stderr for {subcmd} unknown flag"
    assert not probe["doctor_caps_loaded"]
    assert not probe["importlib_metadata_loaded"]


def test_fast_dispatch_falls_back_to_cli_mod_on_import_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """If a direct command module raises ImportError, fractalpus.cli.main falls back cleanly to _get_cli_mod()."""
    import importlib

    from fractalpus import cli

    real_import = importlib.import_module
    calls: list[list[str]] = []

    def _fake_import(name: str, package: str | None = None) -> Any:
        if name == "fractalpus.commands.projects_cmd":
            raise ImportError("simulated missing projects_cmd")
        return real_import(name, package)

    def _fake_cli_main(argv: list[str], **_kwargs: Any) -> int:
        calls.append(list(argv))
        return 77

    monkeypatch.setattr(importlib, "import_module", _fake_import)
    monkeypatch.setattr(cli, "_get_cli_mod", lambda: SimpleNamespace(main=_fake_cli_main))

    rc = cli.main(["projects", "--help"])
    assert rc == 77
    assert calls == [["projects", "--help"]]
