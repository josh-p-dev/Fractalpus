"""Standalone unit tests for the --summary compact output flag in org_bus_supervisor."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import org_bus_supervisor as sup  # noqa: E402


def test_add_watch_cli_args_summary_default_and_flag() -> None:
    parser = argparse.ArgumentParser()
    sup.add_watch_cli_args(parser)

    default_args = parser.parse_args([])
    assert default_args.summary is False

    flagged_args = parser.parse_args(["--summary"])
    assert flagged_args.summary is True


def test_format_supervisor_summary_prune_cards() -> None:
    payload = {
        "shifts_dir": "/tmp/shifts",
        "dry_run": True,
        "scanned": 5,
        "pruned_count": 2,
        "kept": 3,
    }
    line = sup.format_supervisor_summary(payload, command="prune-cards")
    assert "\n" not in line
    assert line.startswith("org-bus-supervisor prune-cards:")
    assert "pruned=2" in line
    assert "dry_run=True" in line
    assert "scanned=5" in line
    assert "kept=3" in line


def test_format_supervisor_summary_rebind() -> None:
    payload = {
        "status": "ok",
        "rebound_count": 3,
        "dry_run": False,
        "new_parent_cid": "parent-new",
    }
    line = sup.format_supervisor_summary(payload, command="rebind")
    assert "\n" not in line
    assert line.startswith("org-bus-supervisor rebind:")
    assert "rebound=3" in line
    assert "status=ok" in line
    assert "dry_run=False" in line


def test_format_supervisor_summary_generic_fallback() -> None:
    payload = {
        "status": "ok",
        "count": 4,
        "extra": "val",
    }
    line = sup.format_supervisor_summary(payload, command="watch")
    assert "\n" not in line
    assert line.startswith("org-bus-supervisor watch:")
    assert "status=ok" in line
    assert "count=4" in line
    assert "extra=val" in line


def test_cmd_prune_cards_json_default(monkeypatch, capsys) -> None:
    report = {
        "shifts_dir": "/tmp/shifts",
        "dry_run": False,
        "scanned": 4,
        "pruned_count": 1,
        "pruned": ["/tmp/shifts/a.json"],
    }
    monkeypatch.setattr(sup, "prune_shift_cards", lambda **_kw: report)

    args = argparse.Namespace(shifts_dir="", repo_root="", dry_run=False, summary=False)
    rc = sup.cmd_prune_cards(args)
    out = capsys.readouterr().out.strip()

    assert rc == 0
    assert json.loads(out) == report


def test_cmd_prune_cards_summary_flag(monkeypatch, capsys) -> None:
    report = {
        "shifts_dir": "/tmp/shifts",
        "dry_run": False,
        "scanned": 4,
        "pruned_count": 1,
        "pruned": ["/tmp/shifts/a.json"],
    }
    monkeypatch.setattr(sup, "prune_shift_cards", lambda **_kw: report)

    args = argparse.Namespace(shifts_dir="", repo_root="", dry_run=False, summary=True)
    rc = sup.cmd_prune_cards(args)
    out = capsys.readouterr().out.strip()

    assert rc == 0
    assert "\n" not in out
    assert out.startswith("org-bus-supervisor prune-cards:")
    assert "pruned=1" in out
    assert not out.startswith("{")


def test_cmd_rebind_json_default(monkeypatch, capsys) -> None:
    result = {
        "status": "ok",
        "rebound_count": 2,
        "rebound": ["c1", "c2"],
        "dry_run": False,
        "new_parent_cid": "p-new",
    }
    monkeypatch.setattr(sup, "rebind_children", lambda **_kw: (result, 0))

    args = argparse.Namespace(
        to_parent="p-new",
        parent_cid="",
        from_parent="p-old",
        manifest="",
        out_manifest="",
        dry_run=False,
        no_notify=False,
        only_live=False,
        exclude=[],
        shifts_dir="",
        repo_root="",
        slot="",
        summary=False,
    )
    rc = sup.cmd_rebind(args)
    out = capsys.readouterr().out.strip()

    assert rc == 0
    assert json.loads(out) == result


def test_cmd_rebind_summary_flag(monkeypatch, capsys) -> None:
    result = {
        "status": "ok",
        "rebound_count": 2,
        "rebound": ["c1", "c2"],
        "dry_run": False,
        "new_parent_cid": "p-new",
    }
    monkeypatch.setattr(sup, "rebind_children", lambda **_kw: (result, 0))

    args = argparse.Namespace(
        to_parent="p-new",
        parent_cid="",
        from_parent="p-old",
        manifest="",
        out_manifest="",
        dry_run=False,
        no_notify=False,
        only_live=False,
        exclude=[],
        shifts_dir="",
        repo_root="",
        slot="",
        summary=True,
    )
    rc = sup.cmd_rebind(args)
    out = capsys.readouterr().out.strip()

    assert rc == 0
    assert "\n" not in out
    assert out.startswith("org-bus-supervisor rebind:")
    assert "rebound=2" in out
    assert not out.startswith("{")
