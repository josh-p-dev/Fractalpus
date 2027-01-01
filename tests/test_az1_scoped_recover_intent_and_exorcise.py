"""Behavioral tests for AZ-1 scoped recover-intent and exorcise CLI commands."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from fractalpus.commands.exorcise_cmd import _dispatch_exorcise
from fractalpus.commands.recover_intent_cmd import _dispatch_recover_intent


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True)


def _git_commit_all(repo: Path, message: str) -> str:
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", message], cwd=str(repo), check=True, capture_output=True)
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _parse_json_stdout(capsys: pytest.CaptureFixture[str]) -> dict:
    out = capsys.readouterr().out.strip()
    return json.loads(out)


def test_recover_intent_scan_excludes_gitignore_and_archives_by_default(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".gitignore").write_text("ignored_dir/\n*.log\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / "ignored_dir").mkdir()
    (tmp_path / "ignored_dir" / "secret.txt").write_text("nope\n", encoding="utf-8")
    (tmp_path / "debug.log").write_text("log\n", encoding="utf-8")
    (tmp_path / "archive").mkdir()
    (tmp_path / "archive" / "old.py").write_text("old\n", encoding="utf-8")
    (tmp_path / ".ops" / "archive").mkdir(parents=True)
    (tmp_path / ".ops" / "archive" / "snap.json").write_text("{}\n", encoding="utf-8")

    rc = _dispatch_recover_intent(["scan", "--repo-root", str(tmp_path), "--json"])
    assert rc == 0
    payload = _parse_json_stdout(capsys)
    assert payload["ok"] is True
    assert payload["subcommand"] == "scan"
    assert "src/app.py" in payload["files"]
    assert "ignored_dir/secret.txt" not in payload["files"]
    assert "debug.log" not in payload["files"]
    assert "archive/old.py" not in payload["files"]
    assert ".ops/archive/snap.json" not in payload["files"]
    assert payload["partial"] is False
    assert payload["timed_out"] is False
    assert payload["files_skipped"] >= 2
    assert len(payload["heartbeats"]) >= 1

    rc_inc = _dispatch_recover_intent(
        ["scope", "--repo-root", str(tmp_path), "--include-archives", "--json"]
    )
    assert rc_inc == 0
    payload_inc = _parse_json_stdout(capsys)
    assert "archive/old.py" in payload_inc["files"]
    assert ".ops/archive/snap.json" in payload_inc["files"]
    assert "ignored_dir/secret.txt" not in payload_inc["files"]


def test_recover_intent_scan_path_subdir_changed_and_since(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_git_repo(tmp_path)
    (tmp_path / "alpha").mkdir()
    (tmp_path / "beta").mkdir()
    (tmp_path / "alpha" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "beta" / "b.py").write_text("b = 1\n", encoding="utf-8")
    base_sha = _git_commit_all(tmp_path, "initial")

    (tmp_path / "alpha" / "a.py").write_text("a = 2\n", encoding="utf-8")
    (tmp_path / "alpha" / "new.py").write_text("n = 1\n", encoding="utf-8")

    # --path
    assert _dispatch_recover_intent(["scan", "--repo-root", str(tmp_path), "--path", "beta/b.py", "--json"]) == 0
    assert _parse_json_stdout(capsys)["files"] == ["beta/b.py"]

    # --subdir
    assert _dispatch_recover_intent(["scan", "--repo-root", str(tmp_path), "--subdir", "alpha", "--json"]) == 0
    assert sorted(_parse_json_stdout(capsys)["files"]) == ["alpha/a.py", "alpha/new.py"]

    # --changed and --diff-only alias
    for flag in ("--changed", "--diff-only"):
        assert _dispatch_recover_intent(["scan", "--repo-root", str(tmp_path), flag, "--json"]) == 0
        assert sorted(_parse_json_stdout(capsys)["files"]) == ["alpha/a.py", "alpha/new.py"]

    # --since <commit>
    _git_commit_all(tmp_path, "update alpha")
    assert _dispatch_recover_intent(["scan", "--repo-root", str(tmp_path), "--since", base_sha, "--json"]) == 0
    assert sorted(_parse_json_stdout(capsys)["files"]) == ["alpha/a.py", "alpha/new.py"]


def test_exorcise_scoped_flags_and_diff_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_git_repo(tmp_path)
    (tmp_path / "pkg").mkdir()
    (tmp_path / "other").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "other" / "keep.py").write_text("y = 1\n", encoding="utf-8")
    base_sha = _git_commit_all(tmp_path, "base")

    (tmp_path / "pkg" / "mod.py").write_text("x = 2\n", encoding="utf-8")

    rc = _dispatch_exorcise(["reap", "--repo-root", str(tmp_path), "--diff-only", "--json"])
    assert rc == 0
    payload = _parse_json_stdout(capsys)
    assert payload["partial"] is False
    assert payload["timed_out"] is False
    assert payload["files_scanned"] == 1
    assert payload["scope"]["changed"] is True

    rc_since = _dispatch_exorcise(["--repo-root", str(tmp_path), "--since", base_sha, "--subdir", "pkg", "--json"])
    assert rc_since == 0
    payload_since = _parse_json_stdout(capsys)
    assert payload_since["files_scanned"] == 1
    assert payload_since["scope"]["subdirs"] == ["pkg"]


def test_timeout_returns_structured_partial_receipt_on_both_commands(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for idx in range(10):
        (tmp_path / f"file_{idx}.py").write_text(f"v = {idx}\n", encoding="utf-8")

    # Simulate monotonic clock advancing past timeout on the first item check
    ticks = iter([0.0, 0.01, 5.0, 5.01, 5.02, 5.03, 5.04, 5.05])
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks, 10.0))

    rc_ri = _dispatch_recover_intent(
        ["scan", "--repo-root", str(tmp_path), "--timeout-sec", "0.5", "--json"]
    )
    assert rc_ri == 0
    ri_payload = _parse_json_stdout(capsys)
    assert ri_payload["timed_out"] is True
    assert ri_payload["partial"] is True
    assert ri_payload["elapsed_sec"] >= 0.5
    assert "files_scanned" in ri_payload
    assert "files_skipped" in ri_payload
    assert any(hb["status"] == "timed_out" for hb in ri_payload["heartbeats"])

    ticks2 = iter([0.0, 0.01, 5.0, 5.01, 5.02, 5.03, 5.04, 5.05])
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks2, 10.0))

    rc_ex = _dispatch_exorcise(
        ["reap", "--repo-root", str(tmp_path), "--timeout-sec", "0.5", "--json"]
    )
    assert rc_ex == 0
    ex_payload = _parse_json_stdout(capsys)
    assert ex_payload["timed_out"] is True
    assert ex_payload["partial"] is True
    assert ex_payload["elapsed_sec"] >= 0.5
    assert "files_scanned" in ex_payload
    assert "files_skipped" in ex_payload
    assert any(hb["status"] == "timed_out" for hb in ex_payload["heartbeats"])
