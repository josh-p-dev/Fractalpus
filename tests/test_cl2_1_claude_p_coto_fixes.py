"""Tests for CL2-1 (#9396): peer_reviewer.py and invoke_claude_portable.py fixes."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts import invoke_claude_portable as icp
from scripts import peer_reviewer as pr


def _make_fake_exe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    return path


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )


def test_collect_git_diff_excludes_ops_git_and_lock_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")

    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / ".ops").mkdir()
    (repo / ".ops" / "capability_ledger.jsonl").write_text("{}\n", encoding="utf-8")
    (repo / ".ops" / "capability_ledger.jsonl.lock").write_text("lock\n", encoding="utf-8")
    (repo / ".ops" / "fractalpus.json").write_text("{}\n", encoding="utf-8")
    (repo / "foo.lock").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")

    # Modify tracked files
    (repo / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
    (repo / ".ops" / "capability_ledger.jsonl").write_text('{"a": 1}\n', encoding="utf-8")
    (repo / ".ops" / "capability_ledger.jsonl.lock").write_text("lock2\n", encoding="utf-8")
    (repo / ".ops" / "fractalpus.json").write_text('{"k": "v"}\n', encoding="utf-8")
    (repo / "foo.lock").write_text("v2\n", encoding="utf-8")

    # Add untracked excluded and included files
    (repo / "untracked.lock").write_text("u\n", encoding="utf-8")
    (repo / ".ops" / "extra.json").write_text("{}\n", encoding="utf-8")
    (repo / "src" / "new_mod.py").write_text("y = 3\n", encoding="utf-8")

    files, diff_text = pr._collect_git_diff(repo)

    assert "src/app.py" in files
    assert "src/new_mod.py" in files
    assert not any(f.startswith((".ops/", ".git/")) or f.endswith(".lock") for f in files)
    assert "src/app.py" in diff_text
    assert ".ops/" not in diff_text
    assert "foo.lock" not in diff_text
    assert "capability_ledger" not in diff_text


def test_detect_peer_reviewers_unified_claude_code_with_null_default_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "invoke_claude_portable", icp)
    monkeypatch.setattr(icp, "discover_claude_cli", lambda **_kw: "/synthetic/bin/claude")

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"peer_reviewers": {"claude_code": {"enabled": False}}}),
        encoding="utf-8",
    )

    det = pr.detect_peer_reviewers(cwd=tmp_path)
    providers = det["providers"]

    assert "claude_code" in providers
    assert "claude-code" not in providers

    cc = providers["claude_code"]
    for key in (
        "binary_path",
        "consent_status",
        "next_step",
        "available",
        "cli_available",
        "enabled",
        "effort",
        "default_model",
    ):
        assert key in cc

    assert cc["binary_path"] == "/synthetic/bin/claude"
    assert cc["available"] is True
    assert cc["cli_available"] is True
    assert cc["enabled"] is False
    assert cc["consent_status"] == "unasked"
    assert cc["next_step"] == "fractalpus peer-review enable claude-code"
    assert cc["default_model"] is None
    assert "default_model_scrubbed" not in cc


def test_run_claude_auth_failure_writes_meta_json_not_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_exe = _make_fake_exe(tmp_path / "bin" / "claude")
    out_file = tmp_path / "review.md"
    meta_file = tmp_path / "review.meta.json"

    def fake_auth_fail(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=1,
            stdout="",
            stderr="Not logged in - Please run /login",
        )

    monkeypatch.setattr(icp.subprocess, "run", fake_auth_fail)

    receipt = icp.run_claude(
        "review prompt",
        cwd=tmp_path,
        output_path=out_file,
        meta_json_path=meta_file,
        claude_exe=str(fake_exe),
        policy_root=tmp_path,
    )

    assert receipt.exit_code == 1
    assert receipt.status == "failed"
    assert receipt.output_path is None
    assert receipt.meta_path == str(meta_file.resolve())
    assert receipt.auth_required is True
    assert receipt.auth_hint == icp.CLAUDE_AUTH_HINT
    assert not out_file.exists()

    assert meta_file.is_file()
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    assert meta["exit_code"] == 1
    assert meta["status"] == "failed"
    assert meta["auth_required"] is True
    assert meta["auth_hint"] == icp.CLAUDE_AUTH_HINT
    assert meta["output_path"] is None
    assert meta["completed_utc"]


def test_run_claude_non_auth_failure_writes_meta_json_without_auth_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_exe = _make_fake_exe(tmp_path / "bin" / "claude")
    out_file = tmp_path / "review.md"
    meta_file = tmp_path / "review.meta.json"

    def fake_fail(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=2,
            stdout="",
            stderr="boom",
        )

    monkeypatch.setattr(icp.subprocess, "run", fake_fail)

    receipt = icp.run_claude(
        "review prompt",
        cwd=tmp_path,
        output_path=out_file,
        meta_json_path=meta_file,
        claude_exe=str(fake_exe),
        policy_root=tmp_path,
    )

    assert receipt.exit_code == 2
    assert receipt.auth_required is False
    assert receipt.auth_hint is None
    assert not out_file.exists()
    assert meta_file.is_file()

    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    assert meta["exit_code"] == 2
    assert meta["status"] == "failed"
    assert meta["auth_required"] is False
    assert meta["auth_hint"] is None
    assert meta["output_path"] is None


def test_run_claude_timeout_writes_meta_json_not_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_exe = _make_fake_exe(tmp_path / "bin" / "claude")
    out_file = tmp_path / "review.md"
    meta_file = tmp_path / "review.meta.json"

    def fake_timeout(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)

    monkeypatch.setattr(icp.subprocess, "run", fake_timeout)

    receipt = icp.run_claude(
        "review prompt",
        cwd=tmp_path,
        output_path=out_file,
        meta_json_path=meta_file,
        timeout=5,
        claude_exe=str(fake_exe),
        policy_root=tmp_path,
    )

    assert receipt.exit_code == 124
    assert receipt.status == "timeout"
    assert receipt.output_path is None
    assert receipt.meta_path == str(meta_file.resolve())
    assert not out_file.exists()
    assert meta_file.is_file()

    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    assert meta["exit_code"] == 124
    assert meta["status"] == "timeout"
    assert meta["output_path"] is None
    assert meta["completed_utc"]
