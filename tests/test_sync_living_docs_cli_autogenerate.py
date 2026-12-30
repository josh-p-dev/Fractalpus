"""Behavioral regression tests for auto-generated CLI command index in living docs.

Proves that ``scripts/sync_living_docs.py --write`` automatically discovers and
renders every registered top-level CLI subcommand into marked autogen blocks in
both ``llms.txt`` and ``docs/AGENT-SETUP.md``, eliminating
``doc_missing_cli_command`` findings in ``scripts/check_public_hygiene.py``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from scripts import check_public_hygiene, sync_living_docs

REPO_ROOT = Path(__file__).resolve().parents[1]


def _build_minimal_repo(tmp_path: Path, *, extra_cli_cell_cmd: str = "demo-alpha") -> Path:
    """Create a minimal repo layout with CLI cells, manifest, llms.txt, and AGENT-SETUP.md."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "5.8.1"\n',
        encoding="utf-8",
    )
    (tmp_path / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "5.8.1"}) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [5.8.1] - 2026-12-29\n\n- Auto CLI doc sync.\n",
        encoding="utf-8",
    )

    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    (scripts_dir / "fractalpus_cli.py").write_text(
        "import argparse\n"
        "def build_parser():\n"
        "    parser = argparse.ArgumentParser()\n"
        "    sub = parser.add_subparsers()\n"
        '    sub.add_parser("status")\n'
        '    sub.add_parser("doctor")\n'
        "    return parser\n",
        encoding="utf-8",
    )

    cells_dir = tmp_path / "fractalpus" / "commands" / "cli_cells"
    cells_dir.mkdir(parents=True, exist_ok=True)
    (cells_dir / "extra_cell.py").write_text(
        "def register_parser(subparsers):\n"
        f'    subparsers.add_parser("{extra_cli_cell_cmd}")\n',
        encoding="utf-8",
    )

    docs_dir = tmp_path / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": "1.0",
        "generator": "scripts/sync_living_docs.py",
        "remediation_command": "python -B scripts/sync_living_docs.py --write",
        "version_source": "pyproject.toml",
        "docs": [
            {
                "path": "llms.txt",
                "required": True,
                "expected_version_header": {
                    "pattern": r"^#\s+Fractalpus \(`(?P<version>\d+\.\d+\.\d+)`\)$",
                    "template": "# Fractalpus (`{version}`)",
                    "v_prefix": False,
                },
                "version_replacements": [],
                "autogen_blocks": [
                    {
                        "id": "cli_commands_index",
                        "start_marker": "<!-- FRACTALPUS:AUTOGEN:CLI_COMMANDS:START -->",
                        "end_marker": "<!-- FRACTALPUS:AUTOGEN:CLI_COMMANDS:END -->",
                        "generator": "cli_commands_index",
                    }
                ],
                "forbidden_stale_live_headings": [],
            },
            {
                "path": "docs/AGENT-SETUP.md",
                "required": True,
                "expected_version_header": {
                    "pattern": r"^#\s+Fractalpus \(`v(?P<version>\d+\.\d+\.\d+)`\) — Agent-Native Setup & Configuration Reference$",
                    "template": "# Fractalpus (`v{version}`) — Agent-Native Setup & Configuration Reference",
                    "v_prefix": True,
                },
                "version_replacements": [],
                "autogen_blocks": [
                    {
                        "id": "cli_commands_index",
                        "start_marker": "<!-- FRACTALPUS:AUTOGEN:CLI_COMMANDS:START -->",
                        "end_marker": "<!-- FRACTALPUS:AUTOGEN:CLI_COMMANDS:END -->",
                        "generator": "cli_commands_index",
                    }
                ],
                "forbidden_stale_live_headings": [],
            },
        ],
    }
    (docs_dir / "LIVING_DOCS_MANIFEST.json").write_text(
        json.dumps(manifest, indent=2) + "\n",
        encoding="utf-8",
    )

    (tmp_path / "llms.txt").write_text(
        "# Fractalpus (`5.8.1`)\n\n"
        "<!-- FRACTALPUS:AUTOGEN:CLI_COMMANDS:START -->\n"
        "<!-- FRACTALPUS:AUTOGEN:CLI_COMMANDS:END -->\n",
        encoding="utf-8",
    )
    (docs_dir / "AGENT-SETUP.md").write_text(
        "# Fractalpus (`v5.8.1`) — Agent-Native Setup & Configuration Reference\n\n"
        "<!-- FRACTALPUS:AUTOGEN:CLI_COMMANDS:START -->\n"
        "<!-- FRACTALPUS:AUTOGEN:CLI_COMMANDS:END -->\n",
        encoding="utf-8",
    )
    return tmp_path


def test_sync_living_docs_write_autogenerates_cli_commands_and_clears_drift(tmp_path: Path) -> None:
    repo = _build_minimal_repo(tmp_path, extra_cli_cell_cmd="brand-new-subcmd")

    before_check = sync_living_docs.check_living_docs(repo, offline=True)
    assert before_check["exit_code"] == 1
    assert any(m["label"] == "autogen.cli_commands_index" for m in before_check["mismatches"])

    write_res = sync_living_docs.sync_living_docs(repo, write=True, offline=True)
    assert write_res["exit_code"] == 0, write_res["mismatches"]

    for rel_doc in ("llms.txt", "docs/AGENT-SETUP.md"):
        text = (repo / rel_doc).read_text(encoding="utf-8")
        for expected_cmd in ("doctor", "status", "brand-new-subcmd"):
            assert re.search(rf"fractalpus\s+{re.escape(expected_cmd)}\b", text), (
                f"{rel_doc} missing autogenerated 'fractalpus {expected_cmd}'"
            )

    after_check = sync_living_docs.check_living_docs(repo, offline=True)
    assert after_check["exit_code"] == 0, after_check["mismatches"]


def test_live_repo_cli_commands_synced_with_zero_doc_missing_cli_command() -> None:
    cli_cmds, err = check_public_hygiene._discover_cli_subcommands(REPO_ROOT)
    assert err is None
    assert cli_cmds

    for rel_doc in ("llms.txt", "docs/AGENT-SETUP.md"):
        text = (REPO_ROOT / rel_doc).read_text(encoding="utf-8")
        assert "<!-- FRACTALPUS:AUTOGEN:CLI_COMMANDS:START -->" in text
        assert "<!-- FRACTALPUS:AUTOGEN:CLI_COMMANDS:END -->" in text
        missing = [
            cmd for cmd in cli_cmds if not re.search(rf"fractalpus\s+{re.escape(cmd)}\b", text)
        ]
        assert missing == [], f"{rel_doc} missing CLI commands: {missing}"
