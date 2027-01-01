"""Behavioral tests for the ``metabolic`` drop-in CLI command cell wiring."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from fractalpus.commands import metabolic_cmd


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    metabolic_cmd.register_parser(subparsers)
    return parser


def test_command_spec_exports_metabolic() -> None:
    assert metabolic_cmd.COMMAND_SPEC.name == "metabolic"
    assert metabolic_cmd.COMMAND_SPEC.handler is metabolic_cmd.cmd_metabolic


def test_ledger_subcommand_summarizes_entries(tmp_path: Path, capsys) -> None:
    ledger_path = tmp_path / "ledger.jsonl"
    ledger_path.write_text("", encoding="utf-8")
    args = _build_parser().parse_args(
        ["metabolic", "ledger", "--ledger-path", str(ledger_path), "--json"]
    )
    rc = args.func(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload, dict)


def test_scout_subcommand_ranks_bounties(tmp_path: Path, capsys) -> None:
    fixture_path = tmp_path / "bounties.json"
    fixture_path.write_text(
        json.dumps(
            [
                {
                    "bounty_id": "b-1",
                    "title": "Fix parser edge case",
                    "repo": "example/repo",
                    "license": "MIT",
                    "reward_usd": 250.0,
                    "url": "https://example.invalid/b-1",
                }
            ]
        ),
        encoding="utf-8",
    )
    args = _build_parser().parse_args(
        ["metabolic", "scout", "--fixture", str(fixture_path), "--json"]
    )
    rc = args.func(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] == 1
    assert len(payload["ranked"]) == 1


def test_cloud_scaffold_subcommand_creates_valid_scaffold(tmp_path: Path, capsys) -> None:
    target = tmp_path / "exorcist_demo"
    args = _build_parser().parse_args(
        [
            "metabolic",
            "cloud-scaffold",
            "--target-dir",
            str(target),
            "--worker-name",
            "df-8452-demo",
            "--json",
        ]
    )
    rc = args.func(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["validation"]["ok"] is True
    assert (target / "wrangler.jsonc").exists()


def test_dossier_subcommand_runs_sandbox_and_triple_lock(tmp_path: Path, capsys) -> None:
    import subprocess

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init", str(repo_dir)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.email", "test@example.invalid"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.name", "Test User"],
        check=True,
        capture_output=True,
    )
    (repo_dir / "README.md").write_text("ok\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo_dir), "add", "README.md"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )

    out_dir = tmp_path / "dossier_out"
    args = _build_parser().parse_args(
        [
            "metabolic",
            "dossier",
            "--repo-path",
            str(repo_dir),
            "--title",
            "DF-8452 Wiring Check",
            "--output-dir",
            str(out_dir),
            "--json",
            "--command",
            sys.executable,
            "-c",
            "print('ok')",
        ]
    )
    rc = args.func(args)
    payload = json.loads(capsys.readouterr().out)
    assert "verdict" in payload
    assert "locks" in payload["verdict"]
    assert rc in (0, 1)
    if rc == 0:
        assert payload["ok"] is True
        assert payload["receipt"]["exit_code"] == 0
        assert "dossier" in payload
    else:
        assert payload["ok"] is False
        assert payload["verdict"]["status"] == "blocked"
