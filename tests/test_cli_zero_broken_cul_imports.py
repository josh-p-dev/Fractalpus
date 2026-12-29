"""Regression tests for zero broken legacy `cul` / `contributor_economy` CLI imports."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from fractalpus.commands import hands_cmd
from fractalpus.commands.cli_cells import contrib_ship_cell

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_hands_cmd_has_no_deleted_cul_module_imports() -> None:
    source = (REPO_ROOT / "fractalpus" / "commands" / "hands_cmd.py").read_text(encoding="utf-8")
    assert '"cul.culd_client"' not in source
    assert '"cul.defect_ticket"' not in source
    assert 'add_parser("cul"' not in source


def test_hands_cmd_defect_handler_resolves_ghost_hands_defect_ticket(capsys) -> None:
    rc = hands_cmd.cmd_cul_defect(argparse.Namespace(json=True))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["ticket"] == "DefectTicket"


def test_cli_hands_and_ghost_hands_help_and_no_cul_subcommand() -> None:
    proc_hands = subprocess.run(
        [sys.executable, "-m", "fractalpus", "hands", "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_hands.returncode == 0, proc_hands.stderr
    assert "ModuleNotFoundError" not in proc_hands.stderr

    proc_cul = subprocess.run(
        [sys.executable, "-m", "fractalpus", "cul", "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_cul.returncode != 0


def test_cli_contribute_help_and_graceful_missing_module(capsys) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "contribute", "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "ModuleNotFoundError" not in proc.stderr

    rc = contrib_ship_cell.cmd_contribute(
        argparse.Namespace(contribute_command="status", json=True)
    )
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "contributor_economy" in payload["error"]
