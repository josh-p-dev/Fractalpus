"""End-to-end tests for the $0 pre-PR peer-review antibodies gate."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from fractalpus.commands.pre_pr_antibodies_cmd import cmd_pre_pr_antibodies
from fractalpus.review_antibodies import (
    DEFAULT_ANTIBODIES_REL_PATH,
    RULE_DEAD_UNIMPORTED_MODULE,
    RULE_HOLLOW_MOCK_TESTS,
    RULE_MISSING_ALLOWLIST_WIRING,
    load_compiled_antibodies,
    mine_hold_receipts,
    run_pre_pr_antibodies,
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@fractalpus.local")
    _git(repo, "config", "user.name", "Fractalpus Test")
    pkg = repo / "fractalpus"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text('"""Test package."""\n', encoding="utf-8")
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")


def test_mine_hold_receipts_compiles_deterministic_rules_and_persists(tmp_path: Path) -> None:
    receipts = [
        {
            "id": "hold-001",
            "verdict": "HOLD",
            "reason": "dead unimported module fractalpus/orphan_feature.py added with no callers",
            "files": ["fractalpus/orphan_feature.py"],
        },
        {
            "id": "hold-002",
            "verdict": "HOLD",
            "reason": "dead unimported module fractalpus/stale_helper.py is never imported",
            "files": ["fractalpus/stale_helper.py"],
        },
        {
            "id": "hold-003",
            "verdict": "HOLD",
            "reason": "hollow mock tautology in tests/test_fake.py (TDD_THEATER)",
            "files": ["tests/test_fake.py"],
        },
        {
            "id": "hold-004",
            "verdict": "HOLD",
            "reason": "missing allowlist wiring for new command in allowlist config",
            "files": ["fractalpus/commands/new_cmd.py"],
        },
    ]

    compiled = mine_hold_receipts(tmp_path, receipts=receipts, min_occurrences=1)

    assert compiled["cost_usd"] == 0.0
    out_path = tmp_path / DEFAULT_ANTIBODIES_REL_PATH
    assert out_path.is_file()

    persisted = json.loads(out_path.read_text(encoding="utf-8"))
    assert persisted["cost_usd"] == 0.0
    assert "rules" in persisted

    loaded = load_compiled_antibodies(tmp_path)
    rule_ids = {rule.rule_id for rule in loaded}
    assert RULE_DEAD_UNIMPORTED_MODULE in rule_ids
    assert RULE_HOLLOW_MOCK_TESTS in rule_ids
    assert RULE_MISSING_ALLOWLIST_WIRING in rule_ids

    by_id = {rule.rule_id: rule for rule in loaded}
    dead_rule = by_id[RULE_DEAD_UNIMPORTED_MODULE]
    assert dead_rule.occurrence_count >= 2
    assert len(dead_rule.provenance) >= 2


def test_run_pre_pr_antibodies_blocks_dead_module_and_hollow_mock_test(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)

    dead_module = tmp_path / "fractalpus" / "orphan_widget.py"
    dead_module.write_text(
        "def compute_answer() -> int:\n    return 42\n",
        encoding="utf-8",
    )

    hollow_test = tmp_path / "tests" / "test_hollow_widget.py"
    hollow_test.write_text(
        "from unittest.mock import MagicMock\n"
        "\n"
        "def test_hollow_mock_tautology() -> None:\n"
        "    mock = MagicMock()\n"
        "    mock.run.return_value = True\n"
        "    assert mock.run() is True\n",
        encoding="utf-8",
    )

    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "add dead module and hollow mock test")

    start = time.monotonic()
    result = run_pre_pr_antibodies(
        tmp_path,
        changed_files=[
            "fractalpus/orphan_widget.py",
            "tests/test_hollow_widget.py",
        ],
    )
    elapsed_ms = (time.monotonic() - start) * 1000.0

    assert result.ok is False
    assert result.cost_usd == 0.0
    assert elapsed_ms < 5000.0

    found_rules = {finding.rule_id for finding in result.findings}
    assert RULE_DEAD_UNIMPORTED_MODULE in found_rules
    assert RULE_HOLLOW_MOCK_TESTS in found_rules


def test_clean_repo_passes_and_cli_emits_valid_json(tmp_path: Path, capsys: object) -> None:
    _init_git_repo(tmp_path)

    module_file = tmp_path / "fractalpus" / "adder.py"
    module_file.write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (tmp_path / "fractalpus" / "__init__.py").write_text(
        "from fractalpus.adder import add\n__all__ = ['add']\n",
        encoding="utf-8",
    )
    test_file = tmp_path / "tests" / "test_adder.py"
    test_file.write_text(
        "from fractalpus.adder import add\n"
        "\n"
        "def test_add_real_behavior() -> None:\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "add clean module and real test")

    result = run_pre_pr_antibodies(
        tmp_path,
        changed_files=["fractalpus/adder.py", "tests/test_adder.py"],
    )
    assert result.ok is True
    assert result.findings == []
    assert result.cost_usd == 0.0

    # Test handler directly for deterministic exit code + JSON output
    args = argparse.Namespace(
        mine=False,
        check=True,
        base=None,
        repo_root=str(tmp_path),
        json=True,
    )
    exit_code = cmd_pre_pr_antibodies(args)
    assert exit_code == 0

    captured = capsys.readouterr()  # type: ignore[attr-defined]
    parsed = json.loads(captured.out)
    assert parsed["ok"] is True
    assert parsed["findings"] == []

    # Test CLI entry point end-to-end
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.fractalpus_cli",
            "pre-pr-antibodies",
            "--check",
            "--repo-root",
            str(tmp_path),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    cli_payload = json.loads(proc.stdout)
    assert cli_payload["ok"] is True
    assert cli_payload["findings"] == []
