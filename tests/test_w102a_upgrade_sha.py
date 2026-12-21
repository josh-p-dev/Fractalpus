"""Regression tests for #1253: reconcile stale resolved commit_sha with pip's resolved SHA."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import fractalpus_cli  # noqa: E402


def test_extract_resolved_commit_sha() -> None:
    stale = "78093dbb11111111111111111111111111111111"
    newer = "d0afbb8d1e01e9aae0f664fc20293ccaf66fa7b5"
    pip_output = (
        "Collecting fractalpus @ git+https://github.com/josh-p-dev/Fractalpus.git@main\n"
        "  Cloning https://github.com/josh-p-dev/Fractalpus.git (to revision main) to /tmp/pip-xxx\n"
        f"  Resolved https://github.com/josh-p-dev/Fractalpus.git to commit {newer}\n"
        "Successfully installed fractalpus-2.3.0\n"
    )
    assert fractalpus_cli._extract_resolved_commit_sha(pip_output) == newer
    assert fractalpus_cli._extract_resolved_commit_sha("no commit here") is None
    assert fractalpus_cli._extract_resolved_commit_sha("") is None
    # Multiple lines: take the last resolved commit SHA.
    multi = (
        f"Resolved https://github.com/josh-p-dev/Fractalpus.git to commit {stale}\n"
        f"Resolved https://github.com/josh-p-dev/Fractalpus.git to commit {newer}\n"
    )
    assert fractalpus_cli._extract_resolved_commit_sha(multi) == newer


def test_upgrade_from_github_reconciles_stale_sha_with_pip_output(
    tmp_path: Path, capsys: object
) -> None:
    repo_dir = tmp_path / "repo"
    ops_dir = repo_dir / ".ops"
    ops_dir.mkdir(parents=True)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True)

    stale_sha = "78093dbb11111111111111111111111111111111"
    newer_sha = "d0afbb8d1e01e9aae0f664fc20293ccaf66fa7b5"
    lock_path = ops_dir / "fractalpus.lock.json"
    lock_path.write_text(
        json.dumps(
            {
                "repo": "josh-p-dev/Fractalpus",
                "ref": "main",
                "commit_sha": stale_sha,
                "installed_version": "2.3.0",
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    pip_detail = (
        "Collecting fractalpus @ git+https://github.com/josh-p-dev/Fractalpus.git@main\n"
        f"  Resolved https://github.com/josh-p-dev/Fractalpus.git to commit {newer_sha}\n"
        "Successfully installed fractalpus-2.3.0\n"
    )

    args = argparse.Namespace(
        repo=str(repo_dir),
        ref="main",
        mode="copy",
        dry_run=False,
        auto_upgrade=True,
        all_repos=False,
        force=False,
        migrate_legacy=False,
        json=True,
    )

    with (
        mock.patch.object(
            fractalpus_cli,
            "_resolve_github_ref",
            return_value={
                "ok": True,
                "repo": "josh-p-dev/Fractalpus",
                "ref": "main",
                "commit_sha": stale_sha,
            },
        ),
        mock.patch.object(
            fractalpus_cli,
            "_pip_install_from_github",
            return_value=(True, pip_detail),
        ),
        mock.patch.object(
            fractalpus_cli,
            "_refresh_plugin_install",
            return_value={"ok": True, "changed": False, "status": "ok", "reason": "copy"},
        ),
        mock.patch.object(
            fractalpus_cli,
            "_run_doctor_subprocess",
            return_value={"ok": True, "checks": []},
        ),
    ):
        rc = fractalpus_cli._cmd_upgrade_from_github(args, plugins_dir=plugins_dir)

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert payload["commit_sha"] == newer_sha
    assert payload["previous_commit_sha"] == stale_sha
    assert payload["changed"] is True
    assert payload["status"] == "upgraded"
    assert payload["lockfile_written"] is True

    written_lock = json.loads(lock_path.read_text(encoding="utf-8"))
    assert written_lock["commit_sha"] == newer_sha
