"""Unit & contract tests for Gen-3 Track S CLI (smartscripts_cmd, hunt_smartscripts_cmd) & skill."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import types
from typing import Any

import pytest

from fractalpus.commands import hunt_smartscripts_cmd, smartscripts_cmd

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_stub_hunter(calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]], *, ok: bool = True) -> types.ModuleType:
    mod = types.ModuleType("fractalpus.smartscripts_hunter")

    def _record(name: str):
        def _fn(*args: Any, **kwargs: Any) -> dict[str, Any]:
            calls.append((name, args, kwargs))
            return {"ok": ok, "fn": name}

        return _fn

    mod.run_hunt_cycle = _record("run_hunt_cycle")
    mod.get_consent_status = _record("get_consent_status")
    mod.set_consent = _record("set_consent")
    mod.revoke_consent = _record("revoke_consent")
    mod.rollback_smartscript = _record("rollback_smartscript")
    mod.promote_smartscript = _record("promote_smartscript")
    mod.compose_workflow_dag = _record("compose_workflow_dag")
    return mod


def test_smartscripts_skill_present_and_legacy_skills_deleted() -> None:
    skill_md = REPO_ROOT / "skills" / "smartscripts" / "SKILL.md"
    assert skill_md.is_file(), f"Missing unified skill: {skill_md}"
    text = skill_md.read_text(encoding="utf-8")
    assert text.startswith("---\n") or text.startswith("---\r\n")
    assert "name: smartscripts" in text
    assert "fractalpus smartscripts" in text
    for legacy in ("hunt-smartscripts", "compose-now", "auto-composer"):
        assert not (REPO_ROOT / "skills" / legacy).exists(), f"Legacy skill should be deleted: {legacy}"


def test_hunt_smartscripts_cmd_is_thin_and_forwards(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    cmd_path = REPO_ROOT / "fractalpus" / "commands" / "hunt_smartscripts_cmd.py"
    lines = cmd_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 55, f"hunt_smartscripts_cmd.py should be thin (<=55 lines), got {len(lines)}"

    spec = hunt_smartscripts_cmd.COMMAND_SPEC
    assert spec.name == "hunt-smartscripts"
    assert spec.passthrough is True
    assert spec.group == "smartscripts"
    assert spec.dispatch is not None

    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    stub = _make_stub_hunter(calls, ok=True)
    monkeypatch.setitem(sys.modules, "fractalpus.smartscripts_hunter", stub)

    for argv, expected_dry_run in (
        (["--json"], False),
        (["scan", "--json"], False),
        (["hunt", "--dry-run", "--json"], True),
    ):
        rc = spec.dispatch(argv)
        assert rc == 0
        captured = capsys.readouterr()
        assert "deprecated" in captured.err.lower()
        assert "deprecated" not in captured.out.lower()
        payload = json.loads(captured.out)
        assert payload["ok"] is True
        assert payload["fn"] == "run_hunt_cycle"
        assert calls[-1][2]["dry_run"] is expected_dry_run


def test_smartscripts_help_and_empty_args(capsys: pytest.CaptureFixture[str]) -> None:
    for argv in ([], ["--help"], ["-h"]):
        rc = smartscripts_cmd._dispatch_smartscripts_cli(argv)
        assert rc == 0
        out = capsys.readouterr().out
        for token in ("hunt", "consent", "compose", "promote", "rollback", "list", "run", "info"):
            assert token in out


def test_smartscripts_passthrough_legacy_subcommands(monkeypatch: pytest.MonkeyPatch) -> None:
    forwarded_calls: list[list[str]] = []

    def _fake_passthrough(forwarded: list[str]) -> int:
        forwarded_calls.append(list(forwarded))
        return 7

    monkeypatch.setattr(smartscripts_cmd, "_dispatch_smartscripts", _fake_passthrough)

    for argv in (["list", "--json"], ["run", "demo"], ["info", "pack-1"]):
        rc = smartscripts_cmd._dispatch_smartscripts_cli(argv)
        assert rc == 7
        assert forwarded_calls[-1] == argv


def test_smartscripts_hunt_and_exit_codes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setitem(sys.modules, "fractalpus.smartscripts_hunter", _make_stub_hunter(calls, ok=True))

    rc = smartscripts_cmd._dispatch_smartscripts_cli(
        [
            "hunt",
            "--repo-root",
            str(tmp_path),
            "--scope",
            "ops_wal_only",
            "--budget-ms",
            "1500",
            "--dry-run",
            "--no-graduate",
            "--promote-tier2",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"fn": "run_hunt_cycle", "ok": True}
    fn, args, kwargs = calls[-1]
    assert fn == "run_hunt_cycle"
    assert args == (tmp_path.resolve(),)
    assert kwargs == {
        "scope": "ops_wal_only",
        "dry_run": True,
        "budget_ms": 1500,
        "auto_graduate": False,
        "auto_promote_tier2": True,
        "interactive": False,
    }

    monkeypatch.setitem(sys.modules, "fractalpus.smartscripts_hunter", _make_stub_hunter(calls, ok=False))
    rc_fail = smartscripts_cmd._dispatch_smartscripts_cli(["hunt", "--json"])
    assert rc_fail == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_smartscripts_consent_show_set_revoke(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setitem(sys.modules, "fractalpus.smartscripts_hunter", _make_stub_hunter(calls, ok=True))

    assert smartscripts_cmd._dispatch_smartscripts_cli(["consent", "show", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["fn"] == "get_consent_status"
    assert calls[-1][2] == {"repo_root": None}

    assert (
        smartscripts_cmd._dispatch_smartscripts_cli(
            [
                "consent",
                "set",
                "--scope",
                "repo_scoped_transcripts",
                "--mode",
                "once",
                "--global",
                "--repo-root",
                str(tmp_path),
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["fn"] == "set_consent"
    assert calls[-1][1] == ("repo_scoped_transcripts",)
    assert calls[-1][2] == {"mode": "once", "repo_root": tmp_path.resolve(), "global_scope": True}

    assert (
        smartscripts_cmd._dispatch_smartscripts_cli(["consent", "revoke", "--global", "--json"]) == 0
    )
    assert json.loads(capsys.readouterr().out)["fn"] == "revoke_consent"
    assert calls[-1][2] == {"repo_root": None, "global_scope": True}


def test_smartscripts_rollback_and_promote_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setitem(sys.modules, "fractalpus.smartscripts_hunter", _make_stub_hunter(calls, ok=True))

    assert (
        smartscripts_cmd._dispatch_smartscripts_cli(
            ["rollback", "pack-alpha", "--repo-root", str(tmp_path), "--json"]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["fn"] == "rollback_smartscript"
    assert calls[-1][1] == ("pack-alpha",)
    assert calls[-1][2] == {"repo_root": tmp_path.resolve()}

    # Tier 3 without --confirm-public-pr MUST fail closed without calling promote_smartscript
    calls.clear()
    rc_refused = smartscripts_cmd._dispatch_smartscripts_cli(
        ["promote", "pack-alpha", "--tier", "3", "--repo-root", str(tmp_path), "--json"]
    )
    assert rc_refused == 1
    refused = json.loads(capsys.readouterr().out)
    assert refused["ok"] is False
    assert "--confirm-public-pr" in refused["error"]
    assert calls == []

    # Tier 3 with --confirm-public-pr succeeds
    rc_ok = smartscripts_cmd._dispatch_smartscripts_cli(
        [
            "promote",
            "pack-alpha",
            "--tier",
            "3",
            "--confirm-public-pr",
            "--repo-root",
            str(tmp_path),
            "--json",
        ]
    )
    assert rc_ok == 0
    assert json.loads(capsys.readouterr().out)["fn"] == "promote_smartscript"
    assert calls[-1][1] == ("pack-alpha",)
    assert calls[-1][2] == {
        "target_tier": 3,
        "repo_root": tmp_path.resolve(),
        "confirm_public_pr": True,
    }


def test_smartscripts_compose_inline_file_and_errors(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setitem(sys.modules, "fractalpus.smartscripts_hunter", _make_stub_hunter(calls, ok=True))

    steps = [{"id": "s1", "kind": "shell", "cmd": "echo hi"}]
    # Inline JSON
    rc_inline = smartscripts_cmd._dispatch_smartscripts_cli(
        [
            "compose",
            "--name",
            "dag-inline",
            "--steps-json",
            json.dumps(steps),
            "--repo-root",
            str(tmp_path),
            "--json",
        ]
    )
    assert rc_inline == 0
    assert json.loads(capsys.readouterr().out)["fn"] == "compose_workflow_dag"
    assert calls[-1][1] == ("dag-inline", steps)
    assert calls[-1][2] == {"repo_root": tmp_path.resolve(), "graduate": True}

    # JSON file
    steps_file = tmp_path / "steps.json"
    steps_file.write_text(json.dumps(steps), encoding="utf-8")
    rc_file = smartscripts_cmd._dispatch_smartscripts_cli(
        [
            "compose",
            "--name",
            "dag-file",
            "--steps-json",
            str(steps_file),
            "--no-graduate",
            "--repo-root",
            str(tmp_path),
            "--json",
        ]
    )
    assert rc_file == 0
    assert json.loads(capsys.readouterr().out)["fn"] == "compose_workflow_dag"
    assert calls[-1][1] == ("dag-file", steps)
    assert calls[-1][2] == {"repo_root": tmp_path.resolve(), "graduate": False}

    # Invalid inline JSON
    rc_bad = smartscripts_cmd._dispatch_smartscripts_cli(
        ["compose", "--name", "bad", "--steps-json", "[not json", "--json"]
    )
    assert rc_bad == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # Missing file
    rc_missing = smartscripts_cmd._dispatch_smartscripts_cli(
        ["compose", "--name", "missing", "--steps-json", str(tmp_path / "nope.json"), "--json"]
    )
    assert rc_missing == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_lazy_import_cleanliness_subprocess() -> None:
    code = (
        "import sys; "
        "import fractalpus.commands.smartscripts_cmd; "
        "import fractalpus.commands.hunt_smartscripts_cmd; "
        "loaded = [m for m in sys.modules if m == 'fractalpus.smartscripts_hunter' or m.startswith('fractalpus.smartscripts_hunter.')]; "
        "assert not loaded, f'Eagerly imported hunter modules: {loaded}'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
