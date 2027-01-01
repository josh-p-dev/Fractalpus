"""Adversarial tests for HL-1 (#9324): rotate/rotate-shift --epic/--issue/--no-gh-issue & predecessor inheritance."""

from __future__ import annotations

import argparse
import json
import pathlib
from types import SimpleNamespace
from typing import Any

from fractalpus.bus.rebind import register_rebind_commands
from fractalpus.bus.rotate import (
    _default_launch_successor,
    _load_predecessor_issue_binding,
    cmd_atomic_rotate,
    run_atomic_rotate,
    run_shift_rotate,
)


def _write_shift_card(directory: pathlib.Path, filename: str, payload: dict[str, Any]) -> pathlib.Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _make_rebind_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    sub = parser.add_subparsers(dest="_cmd")
    fake_ob = SimpleNamespace(
        _ManifestCompatAction=argparse.Action,
        VALID_TRIGGER_LEVELS={"yellow", "red", "phase_boundary", "manual"},
        _add_telemetry_cli_args=lambda p: None,
    )
    register_rebind_commands(sub, org_bus_mod=fake_ob)
    return parser


def test_cli_parser_accepts_issue_flags_on_rotate_and_rotate_shift() -> None:
    parser = _make_rebind_parser()

    ns_rot = parser.parse_args(
        ["rotate", "--from-cid", "cid-old", "--epic", "9323", "--issue", "9324"]
    )
    assert ns_rot.epic == 9323
    assert ns_rot.issue == 9324
    assert ns_rot.no_gh_issue is False

    ns_rot_no = parser.parse_args(["rotate", "--from-cid", "cid-old", "--no-gh-issue"])
    assert ns_rot_no.epic is None
    assert ns_rot_no.issue is None
    assert ns_rot_no.no_gh_issue is True

    ns_rs = parser.parse_args(
        ["rotate-shift", "--from-cid", "cid-old", "--epic", "9323", "--issue", "9324"]
    )
    assert ns_rs.epic == 9323
    assert ns_rs.issue == 9324
    assert ns_rs.no_gh_issue is False

    ns_rs_no = parser.parse_args(["rotate-shift", "--from-cid", "cid-old", "--no-gh-issue"])
    assert ns_rs_no.no_gh_issue is True


def test_load_predecessor_issue_binding_handles_active_root_and_corrupt_files(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    active_dir = shifts_dir / "active"
    active_dir.mkdir(parents=True)
    (active_dir / "corrupt.json").write_text("{not-json", encoding="utf-8")

    _write_shift_card(
        active_dir,
        "other.json",
        {"conversation_id": "cid-other", "epic_issue": 1, "ticket_issue": 2},
    )
    _write_shift_card(
        shifts_dir,
        "root_pred.json",
        {"cid": "cid-root", "epic_issue": 9001, "ticket_issue": 9002},
    )
    _write_shift_card(
        active_dir,
        "active_pred.json",
        {"conversation_id": "cid-active", "epic_issue": 9323, "ticket_issue": 9324},
    )

    assert _load_predecessor_issue_binding("cid-active", shifts_dir=str(shifts_dir)) == (9323, 9324)
    assert _load_predecessor_issue_binding("cid-root", shifts_dir=str(shifts_dir)) == (9001, 9002)
    assert _load_predecessor_issue_binding("cid-missing", shifts_dir=str(shifts_dir)) == (None, None)


def test_run_atomic_rotate_inherits_predecessor_issue_binding(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    _write_shift_card(
        shifts_dir / "active",
        "pred.json",
        {"conversation_id": "cid-old", "epic_issue": 9323, "ticket_issue": 9324},
    )

    captured: dict[str, Any] = {}

    def fake_launch(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"ok": True, "conversation_id": "cid-new"}

    payload, rc = run_atomic_rotate(
        from_cid="cid-old",
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        launch_fn=fake_launch,
        rebind_fn=lambda **kw: ({"rebound": [], "discovered_count": 0}, 0),
        retire_fn=lambda **kw: {"ok": True},
        org_bus_mod=SimpleNamespace(),
    )

    assert rc == 0
    assert payload["ok"] is True
    assert captured["epic_issue"] == 9323
    assert captured["ticket_issue"] == 9324
    assert captured["no_gh_issue"] is False


def test_run_atomic_rotate_explicit_flags_override_predecessor(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    _write_shift_card(
        shifts_dir / "active",
        "pred.json",
        {"conversation_id": "cid-old", "epic_issue": 100, "ticket_issue": 200},
    )

    captured: dict[str, Any] = {}

    def fake_launch(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"ok": True, "conversation_id": "cid-new"}

    payload, rc = run_atomic_rotate(
        from_cid="cid-old",
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        epic_issue=999,
        launch_fn=fake_launch,
        rebind_fn=lambda **kw: ({"rebound": [], "discovered_count": 0}, 0),
        retire_fn=lambda **kw: {"ok": True},
        org_bus_mod=SimpleNamespace(),
    )

    assert rc == 0
    assert payload["ok"] is True
    assert captured["epic_issue"] == 999
    assert captured["ticket_issue"] == 200
    assert captured["no_gh_issue"] is False


def test_run_atomic_rotate_no_gh_issue_suppresses_inherited_and_explicit(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    _write_shift_card(
        shifts_dir / "active",
        "pred.json",
        {"conversation_id": "cid-old", "epic_issue": 100, "ticket_issue": 200},
    )

    captured: dict[str, Any] = {}

    def fake_launch(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"ok": True, "conversation_id": "cid-new"}

    payload, rc = run_atomic_rotate(
        from_cid="cid-old",
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        epic_issue=999,
        ticket_issue=888,
        no_gh_issue=True,
        launch_fn=fake_launch,
        rebind_fn=lambda **kw: ({"rebound": [], "discovered_count": 0}, 0),
        retire_fn=lambda **kw: {"ok": True},
        org_bus_mod=SimpleNamespace(),
    )

    assert rc == 0
    assert payload["ok"] is True
    assert captured["epic_issue"] is None
    assert captured["ticket_issue"] is None
    assert captured["no_gh_issue"] is True


def test_run_atomic_rotate_dry_run_includes_effective_issue_binding(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    _write_shift_card(
        shifts_dir / "active",
        "pred.json",
        {"conversation_id": "cid-old", "epic_issue": 9323, "ticket_issue": 9324},
    )

    payload, rc = run_atomic_rotate(
        from_cid="cid-old",
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        dry_run=True,
    )
    assert rc == 0
    launch_step = payload["steps"][0]
    assert launch_step["epic_issue"] == 9323
    assert launch_step["ticket_issue"] == 9324
    assert launch_step["no_gh_issue"] is False


def test_run_shift_rotate_inherits_predecessor_issue_binding(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    _write_shift_card(
        shifts_dir / "active",
        "pred.json",
        {"conversation_id": "cid-old", "epic_issue": 9323, "ticket_issue": 9324},
    )

    captured: dict[str, Any] = {}

    def fake_launch(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"ok": True, "conversation_id": "cid-new"}

    payload, rc = run_shift_rotate(
        from_cid="cid-old",
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        no_notify=True,
        launch_fn=fake_launch,
        retire_fn=lambda **kw: {"ok": True},
        hygiene_fn=lambda **kw: {"ok": True},
        org_bus_mod=SimpleNamespace(),
    )

    assert rc == 0
    assert payload["ok"] is True
    assert captured["epic_issue"] == 9323
    assert captured["ticket_issue"] == 9324
    assert captured["no_gh_issue"] is False


def test_default_launch_successor_builds_valid_launch_one_argv(monkeypatch: Any) -> None:
    from fractalpus.bus import resolve_org_bus

    ob = resolve_org_bus(None)
    captured_ns: dict[str, Any] = {}

    def fake_cmd_launch_one(ns: argparse.Namespace) -> int:
        captured_ns["epic"] = getattr(ns, "epic", None)
        captured_ns["issue"] = getattr(ns, "issue", None)
        captured_ns["no_gh_issue"] = getattr(ns, "no_gh_issue", None)
        print(json.dumps({"conversation_id": "cid-launched"}))
        return 0

    monkeypatch.setattr(ob, "cmd_launch_one", fake_cmd_launch_one)

    res_bound = _default_launch_successor(
        ob=ob,
        level="L1",
        role="chief_of_staff",
        slot="cos-rot",
        title="COS Rotated",
        brief_file="",
        brief="handoff",
        model="",
        repo_root="",
        shifts_dir="",
        from_cid="cid-old-1234",
        epic_issue=9323,
        ticket_issue=9324,
        no_gh_issue=False,
    )
    assert res_bound["ok"] is True
    assert captured_ns["epic"] == "9323"
    assert captured_ns["issue"] == "9324"
    assert captured_ns["no_gh_issue"] is False

    res_unbound = _default_launch_successor(
        ob=ob,
        level="L1",
        role="chief_of_staff",
        slot="cos-rot",
        title="COS Rotated",
        brief_file="",
        brief="handoff",
        model="",
        repo_root="",
        shifts_dir="",
        from_cid="cid-old-1234",
        epic_issue=9323,
        ticket_issue=9324,
        no_gh_issue=True,
    )
    assert res_unbound["ok"] is True
    assert not captured_ns["epic"]
    assert not captured_ns["issue"]
    assert captured_ns["no_gh_issue"] is True


def test_cmd_atomic_rotate_forwards_cli_issue_args(tmp_path: pathlib.Path, capsys: Any) -> None:
    ns = argparse.Namespace(
        from_cid="cid-old",
        conversation_id="",
        new_cid="",
        new_conversation_id="",
        level="L1",
        role_level="L1",
        role="builder",
        slot="slot-rot",
        title="Rotated",
        brief_file="",
        brief="",
        model="",
        trigger="yellow",
        trigger_level="yellow",
        manifest="",
        shifts_dir=str(tmp_path / ".ops" / "shifts"),
        repo_root=str(tmp_path),
        project_id="",
        epic=9323,
        issue=9324,
        no_gh_issue=False,
        prefix="[SHIFT-ENDED]",
        archive=True,
        recursive=False,
        no_retire=True,
        no_notify=True,
        dry_run=True,
        exclude_cid=[],
    )
    rc = cmd_atomic_rotate(ns)
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["steps"][0]["epic_issue"] == 9323
    assert out["steps"][0]["ticket_issue"] == 9324
    assert out["steps"][0]["no_gh_issue"] is False
