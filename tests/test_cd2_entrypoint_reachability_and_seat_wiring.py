"""Tests for L3 CD-2 #8316: hands seats/spine CLI wiring and entrypoint reachability gate."""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.hands_cmd import cmd_hands_seats, cmd_hands_spine

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_check_organ_wiring() -> Any:
    script_path = REPO_ROOT / "scripts" / "check_organ_wiring.py"
    spec = importlib.util.spec_from_file_location("check_organ_wiring_cd2_test", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_cmd_hands_seats_json_and_flags(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cmd_hands_seats(
        argparse.Namespace(json=True, status=True, schedule=True)
    )
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["command"] == "hands seats"
    assert payload["invented_caps"] is False
    assert "snapshot" in payload
    assert "active_seat_count" in payload
    assert "desktop_1_protected" in payload
    assert payload["status"] in {"idle", "active", "unavailable"}
    assert "schedule" in payload


def test_cmd_hands_spine_json_and_flags(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cmd_hands_spine(
        argparse.Namespace(json=True, status=True, latency=True)
    )
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["command"] == "hands spine"
    assert "snapshot" in payload
    assert payload["status"] in {"ready", "unavailable"}
    assert "latency" in payload


def test_entrypoint_reachability_synthetic_repo(tmp_path: Path) -> None:
    mod = _load_check_organ_wiring()

    # Root entrypoint in fractalpus/commands/
    (tmp_path / "fractalpus" / "commands").mkdir(parents=True)
    (tmp_path / "fractalpus" / "commands" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "fractalpus" / "commands" / "root_cmd.py").write_text(
        "from fractalpus.used_pkg.worker import run_work\n\n"
        "def main():\n    return run_work()\n",
        encoding="utf-8",
    )

    # Genuinely reachable module
    (tmp_path / "fractalpus" / "used_pkg").mkdir(parents=True)
    (tmp_path / "fractalpus" / "used_pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "fractalpus" / "used_pkg" / "worker.py").write_text(
        "def run_work():\n    return 42\n",
        encoding="utf-8",
    )

    # Isolated 2-module loop: a.py <-> b.py
    (tmp_path / "fractalpus" / "loop_pkg").mkdir(parents=True)
    (tmp_path / "fractalpus" / "loop_pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "fractalpus" / "loop_pkg" / "a.py").write_text(
        "from fractalpus.loop_pkg import b\n", encoding="utf-8"
    )
    (tmp_path / "fractalpus" / "loop_pkg" / "b.py").write_text(
        "from fractalpus.loop_pkg import a\n", encoding="utf-8"
    )

    # __init__.py barrel-only re-exported module (root imports pkg, not submodule)
    (tmp_path / "fractalpus" / "barrel_pkg").mkdir(parents=True)
    (tmp_path / "fractalpus" / "barrel_pkg" / "__init__.py").write_text(
        "from .hidden import secret\n__all__ = ['secret']\n", encoding="utf-8"
    )
    (tmp_path / "fractalpus" / "barrel_pkg" / "hidden.py").write_text(
        "def secret():\n    return 'only-via-barrel'\n", encoding="utf-8"
    )
    (tmp_path / "fractalpus" / "commands" / "barrel_cmd.py").write_text(
        "import fractalpus.barrel_pkg\n", encoding="utf-8"
    )

    report = mod.check_entrypoint_reachability(tmp_path)
    assert report["mode"] == "entrypoint_reachability"
    assert report["passed"] is False
    unreachable = set(report["unreachable_modules"])
    reachable = set(report["reachable_modules"])

    assert "fractalpus/used_pkg/worker.py" in reachable
    assert "fractalpus/loop_pkg/a.py" in unreachable
    assert "fractalpus/loop_pkg/b.py" in unreachable
    assert "fractalpus/barrel_pkg/hidden.py" in unreachable

    finding_rules = {f["rule"] for f in report["findings"]}
    assert finding_rules == {"unreachable_from_entrypoint"}


def test_entrypoint_reachability_real_repo_seat_and_spine() -> None:
    mod = _load_check_organ_wiring()
    report = mod.check_entrypoint_reachability(REPO_ROOT)
    assert report["mode"] == "entrypoint_reachability"
    assert "counts" in report
    reachable = set(report["reachable_modules"])
    assert "fractalpus/desktop_pool/seat_scheduler.py" in reachable
    assert "fractalpus/ghost_hands/multi_seat_spine.py" in reachable
