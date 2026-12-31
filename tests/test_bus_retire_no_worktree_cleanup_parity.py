"""Behavioral parity tests for ``fractalpus bus retire --no-worktree-cleanup``.

Issue #6795 (Epic #6794):
The Python CLI advertises and handles ``--no-worktree-cleanup`` end-to-end,
while the native Blood ``bus_comms`` binary (``verb_retire`` in
``fractalpus-native/bus_comms/lifecycle_rebind_retire.blood``) currently
rejects it with ``BusError.InvalidInput: unknown or incomplete flag in retire``.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.bus import retire as retire_mod
from fractalpus.bus.retire_cells.cli_register import register_retire_commands


def _build_retire_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus bus")
    subparsers = parser.add_subparsers(dest="command")
    register_retire_commands(subparsers)
    return parser


def test_retire_cli_registers_no_worktree_cleanup_flag() -> None:
    parser = _build_retire_parser()

    default_args = parser.parse_args(["retire", "--cid", "cid-default"])
    assert default_args.no_worktree_cleanup is False

    skip_args = parser.parse_args(["retire", "--cid", "cid-skip", "--no-worktree-cleanup"])
    assert skip_args.no_worktree_cleanup is True


def test_cmd_retire_dry_run_accepts_no_worktree_cleanup(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = _build_retire_parser()
    args = parser.parse_args(
        [
            "retire",
            "--cid",
            "cid-dry-run-6795",
            "--dry-run",
            "--no-worktree-cleanup",
            "--repo-root",
            str(tmp_path),
            "--shifts-dir",
            str(tmp_path / "shifts"),
            "--no-reap-orphans",
        ]
    )

    rc = retire_mod.cmd_retire(args)
    captured = capsys.readouterr()

    assert rc == 0
    payload = json.loads(captured.out.strip())
    assert payload["conversation_id"] == "cid-dry-run-6795"
    assert payload["dry_run"] is True


def test_cmd_retire_propagates_skip_worktree_cleanup_to_post_retire_hooks(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_contexts: list[dict[str, Any]] = []

    def _fake_fast_retire(cid: str, **_: Any) -> dict[str, Any]:
        return {
            "conversation_id": cid,
            "archived": True,
            "retired": True,
            "ok": True,
        }

    def _fake_post_retire_hooks(**kwargs: Any) -> dict[str, Any]:
        ctx = kwargs.get("context")
        if isinstance(ctx, dict):
            captured_contexts.append(dict(ctx))
        return {"ok": True}

    real_ob = retire_mod.resolve_org_bus()

    def _fake_call_cs(method: str, payload: dict[str, Any], **_: Any) -> dict[str, Any]:
        del method
        return {
            "conversation": {
                "conversationId": payload.get("conversationId", ""),
                "title": "[SHIFT-ENDED] test",
                "annotations": {"archived": True, "pinned": False},
            }
        }

    monkeypatch.setattr(real_ob, "call_cs", _fake_call_cs)
    monkeypatch.setattr(retire_mod, "fast_retire_conversation", _fake_fast_retire)
    monkeypatch.setattr(retire_mod, "_run_post_retire_hooks", _fake_post_retire_hooks)

    parser = _build_retire_parser()
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    args_skip = parser.parse_args(
        [
            "retire",
            "--cid",
            "cid-skip-6795",
            "--no-recursive",
            "--no-reap-orphans",
            "--no-worktree-cleanup",
            "--repo-root",
            str(tmp_path),
            "--shifts-dir",
            str(shifts_dir),
        ]
    )
    rc_skip = retire_mod.cmd_retire(args_skip)
    assert rc_skip == 0
    assert captured_contexts
    assert captured_contexts[-1].get("skip_worktree_cleanup") is True

    args_default = parser.parse_args(
        [
            "retire",
            "--cid",
            "cid-default-6795",
            "--no-recursive",
            "--no-reap-orphans",
            "--repo-root",
            str(tmp_path),
            "--shifts-dir",
            str(shifts_dir),
        ]
    )
    rc_default = retire_mod.cmd_retire(args_default)
    assert rc_default == 0
    assert captured_contexts[-1].get("skip_worktree_cleanup") is False


def test_python_cli_subprocess_accepts_no_worktree_cleanup_dry_run() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.cli",
            "bus",
            "retire",
            "--dry-run",
            "--no-worktree-cleanup",
            "--cid",
            "cid-subproc-6795",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30.0,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    assert "InvalidInput" not in proc.stderr
    assert "InvalidInput" not in proc.stdout
    payload = json.loads(proc.stdout.strip())
    assert payload["conversation_id"] == "cid-subproc-6795"
    assert payload["dry_run"] is True


@pytest.mark.xfail(
    strict=False,
    reason=(
        "Issue #6795 follow-up (native Blood lane): "
        "fractalpus-native/bus_comms/lifecycle_rebind_retire.blood verb_retire "
        "does not yet accept --no-worktree-cleanup"
    ),
)
def test_native_blood_verb_retire_supports_no_worktree_cleanup() -> None:
    blood_path = (
        pathlib.Path(__file__).resolve().parents[1]
        / "fractalpus-native"
        / "bus_comms"
        / "lifecycle_rebind_retire.blood"
    )
    source = blood_path.read_text(encoding="utf-8")
    assert "--no-worktree-cleanup" in source
