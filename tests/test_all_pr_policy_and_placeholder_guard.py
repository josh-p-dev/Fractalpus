"""Behavioral tests for W3-A all-PR policy guard and doc placeholder leak guard."""

from __future__ import annotations

import datetime
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.rsi.immutable_rails import (
    IMMUTABLE_RAIL_EXIT_CODE,
    ImmutableRailViolation,
    check_all_pr_policy_diff,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_sync_living_docs():
    script_path = REPO_ROOT / "scripts" / "sync_living_docs.py"
    spec = importlib.util.spec_from_file_location("sync_living_docs_w3a", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return proc.stdout


def _init_git_repo(tmp_path: Path, initial_files: dict[str, str]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    for rel, content in initial_files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "checkout", "-b", "feat/test-branch")
    return repo


def _commit_changes(repo: Path, updates: dict[str, str | None], msg: str = "change") -> None:
    for rel, content in updates.items():
        path = repo / rel
        if content is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)


_BASE_WORKFLOW = """name: CI
on: [pull_request]
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - name: Hygiene
        run: python -B scripts/check_public_hygiene.py
      - name: Borax
        run: python -B scripts/borax_stub_audit.py --strict --json
      - name: Anti-theater
        run: python -B scripts/anti_theater_guard.py --strict
      - name: Rails
        run: python -B -m fractalpus.rsi.immutable_rails --self-check --json
"""


def test_all_pr_allows_normal_test_and_source_prs(tmp_path: Path) -> None:
    repo = _init_git_repo(
        tmp_path,
        {
            ".github/workflows/ci.yml": _BASE_WORKFLOW,
            "tests/test_feature.py": "def test_ok():\n    assert 1 == 1\n",
            "fractalpus/feature.py": "def f():\n    return 1\n",
        },
    )
    _commit_changes(
        repo,
        {
            "tests/test_feature.py": "def test_ok():\n    assert 1 == 1\n    assert 2 == 2\n",
            "fractalpus/feature.py": "def f():\n    return 2\n",
        },
    )
    res = check_all_pr_policy_diff(repo, "main...HEAD")
    assert res["ok"] is True
    assert res["exit_code"] == 0
    assert res["mode"] == "all-pr"
    assert res["files_checked"] == []


@pytest.mark.parametrize(
    ("mutated_workflow", "expected_rule"),
    [
        (
            _BASE_WORKFLOW.replace(
                "        run: python -B scripts/check_public_hygiene.py",
                "        continue-on-error: true\n        run: python -B scripts/check_public_hygiene.py",
            ),
            "continue_on_error_true",
        ),
        (
            _BASE_WORKFLOW.replace(
                "        run: python -B scripts/anti_theater_guard.py --strict",
                "        # run: python -B scripts/anti_theater_guard.py --strict\n        run: echo skip",
            ),
            "commented_out_gate",
        ),
        (
            _BASE_WORKFLOW.replace(
                "      - name: Borax\n        run: python -B scripts/borax_stub_audit.py --strict --json\n",
                "",
            ),
            "deleted_gate",
        ),
        (
            _BASE_WORKFLOW.replace(
                "        run: python -B scripts/check_public_hygiene.py",
                "        if: false\n        run: python -B scripts/check_public_hygiene.py",
            ),
            "if_bypass",
        ),
        (
            _BASE_WORKFLOW.replace(
                "        run: python -B scripts/check_public_hygiene.py",
                "        if: ${{ cancelled() }}\n        run: python -B scripts/check_public_hygiene.py",
            ),
            "if_bypass",
        ),
        (
            _BASE_WORKFLOW.replace(
                "        run: python -B scripts/check_public_hygiene.py",
                "        run: python -B scripts/check_public_hygiene.py | grep -v violation",
            ),
            "ci_exclusion_hack",
        ),
    ],
)
def test_all_pr_blocks_workflow_circumventions(
    tmp_path: Path, mutated_workflow: str, expected_rule: str
) -> None:
    repo = _init_git_repo(tmp_path, {".github/workflows/ci.yml": _BASE_WORKFLOW})
    _commit_changes(repo, {".github/workflows/ci.yml": mutated_workflow})
    with pytest.raises(ImmutableRailViolation) as exc_info:
        check_all_pr_policy_diff(repo, "main...HEAD")
    exc = exc_info.value
    assert exc.exit_code == IMMUTABLE_RAIL_EXIT_CODE
    assert exc.violation_code == "NC-RAIL-07"
    rules = {f["rule"] for f in exc.details["findings"]}
    assert expected_rule in rules


def test_all_pr_allows_refactored_gate_step_without_deletion(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, {".github/workflows/ci.yml": _BASE_WORKFLOW})
    refactored = _BASE_WORKFLOW.replace(
        "        run: python -B scripts/borax_stub_audit.py --strict --json",
        "        run: python -B scripts/borax_stub_audit.py --strict --json --format json",
    )
    _commit_changes(repo, {".github/workflows/ci.yml": refactored})
    res = check_all_pr_policy_diff(repo, "main...HEAD")
    assert res["ok"] is True
    assert res["overrides_applied"] == []


def test_all_pr_lint_config_widening_blocked_but_version_bump_allowed(tmp_path: Path) -> None:
    base_pyproject = (
        '[project]\nname = "demo"\nversion = "1.0.0"\n\n'
        '[tool.ruff.lint.per-file-ignores]\n"tests/*" = ["S101"]\n'
    )
    repo_ok = _init_git_repo(tmp_path / "ok", {"pyproject.toml": base_pyproject})
    _commit_changes(repo_ok, {"pyproject.toml": base_pyproject.replace("1.0.0", "1.0.1")})
    assert check_all_pr_policy_diff(repo_ok, "main...HEAD")["ok"] is True

    repo_bad = _init_git_repo(tmp_path / "bad", {"pyproject.toml": base_pyproject})
    _commit_changes(
        repo_bad,
        {"pyproject.toml": base_pyproject + '"fractalpus/*" = ["ALL"]\n'},
    )
    with pytest.raises(ImmutableRailViolation) as exc_info:
        check_all_pr_policy_diff(repo_bad, "main...HEAD")
    assert exc_info.value.violation_code == "NC-RAIL-07"
    assert any(f["rule"] == "lint_ignore_widened" for f in exc_info.value.details["findings"])


def test_all_pr_guard_script_deletion_and_blanket_noqa_blocked(tmp_path: Path) -> None:
    repo_del = _init_git_repo(
        tmp_path / "del",
        {"scripts/anti_theater_guard.py": "def main():\n    return 0\n"},
    )
    _commit_changes(repo_del, {"scripts/anti_theater_guard.py": None})
    with pytest.raises(ImmutableRailViolation) as exc_info:
        check_all_pr_policy_diff(repo_del, "main...HEAD")
    assert exc_info.value.violation_code == "NC-RAIL-07"
    assert any(f["rule"] == "guard_script_deleted" for f in exc_info.value.details["findings"])

    repo_noqa = _init_git_repo(
        tmp_path / "noqa",
        {"scripts/borax_stub_audit.py": "def main():\n    return 0\n"},
    )
    _commit_changes(
        repo_noqa,
        {"scripts/borax_stub_audit.py": "# ruff: noqa\ndef main():\n    return 0\n"},
    )
    with pytest.raises(ImmutableRailViolation) as exc_info:
        check_all_pr_policy_diff(repo_noqa, "main...HEAD")
    assert any(f["rule"] == "blanket_noqa" for f in exc_info.value.details["findings"])


def test_all_pr_audited_overrides_label_inline_and_expired(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "label", {".github/workflows/ci.yml": _BASE_WORKFLOW})
    mutated = _BASE_WORKFLOW.replace(
        "        run: python -B scripts/check_public_hygiene.py",
        "        continue-on-error: true\n        run: python -B scripts/check_public_hygiene.py",
    )
    _commit_changes(repo, {".github/workflows/ci.yml": mutated})

    res_label = check_all_pr_policy_diff(
        repo, "main...HEAD", pr_labels='["enhancement", "policy-change-reviewed"]'
    )
    assert res_label["ok"] is True
    assert len(res_label["overrides_applied"]) == 1
    assert res_label["overrides_applied"][0]["override"]["type"] == "pr_label"

    repo_inline = _init_git_repo(tmp_path / "inline", {".github/workflows/ci.yml": _BASE_WORKFLOW})
    inline_mutated = _BASE_WORKFLOW.replace(
        "        run: python -B scripts/check_public_hygiene.py",
        "        continue-on-error: true  # policy-override: reason=advisory rollout expiry=2099-12-31\n"
        "        run: python -B scripts/check_public_hygiene.py",
    )
    _commit_changes(repo_inline, {".github/workflows/ci.yml": inline_mutated})
    res_inline = check_all_pr_policy_diff(
        repo_inline, "main...HEAD", today=datetime.date(2026, 12, 27)
    )
    assert res_inline["ok"] is True
    assert len(res_inline["overrides_applied"]) == 1
    assert res_inline["overrides_applied"][0]["override"]["type"] == "inline_marker"

    repo_expired = _init_git_repo(tmp_path / "expired", {".github/workflows/ci.yml": _BASE_WORKFLOW})
    expired_mutated = _BASE_WORKFLOW.replace(
        "        run: python -B scripts/check_public_hygiene.py",
        "        continue-on-error: true  # policy-override: reason=old temp expiry=2020-01-01\n"
        "        run: python -B scripts/check_public_hygiene.py",
    )
    _commit_changes(repo_expired, {".github/workflows/ci.yml": expired_mutated})
    with pytest.raises(ImmutableRailViolation) as exc_info:
        check_all_pr_policy_diff(repo_expired, "main...HEAD", today=datetime.date(2026, 12, 27))
    assert len(exc_info.value.details["expired_overrides"]) == 1
    assert exc_info.value.details["expired_overrides"][0]["file"] == ".github/workflows/ci.yml"


def test_all_pr_cli_exit_code_and_json_output(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, {".github/workflows/ci.yml": _BASE_WORKFLOW})
    mutated = _BASE_WORKFLOW.replace(
        "        run: python -B scripts/check_public_hygiene.py",
        "        continue-on-error: true\n        run: python -B scripts/check_public_hygiene.py",
    )
    _commit_changes(repo, {".github/workflows/ci.yml": mutated})

    blocked = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.rsi.immutable_rails",
            "--repo-root",
            str(repo),
            "--git-diff",
            "main...HEAD",
            "--mode",
            "all-pr",
            "--json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert blocked.returncode == IMMUTABLE_RAIL_EXIT_CODE
    payload = json.loads(blocked.stdout)
    assert payload["ok"] is False
    assert payload["violation_code"] == "NC-RAIL-07"

    allowed = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.rsi.immutable_rails",
            "--repo-root",
            str(repo),
            "--git-diff",
            "main...HEAD",
            "--mode",
            "all-pr",
            "--pr-labels",
            '["policy-change-reviewed"]',
            "--json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert allowed.returncode == 0
    ok_payload = json.loads(allowed.stdout)
    assert ok_payload["ok"] is True
    assert len(ok_payload["overrides_applied"]) == 1


@pytest.mark.parametrize(
    "doc_path",
    [
        "README.md",
        "llms.txt",
        "docs/ARCHITECTURE.md",
        "docs/CAPABILITIES-AND-ROADMAP.md",
        "docs/ROADMAP.md",
        "docs/AGENT-SETUP.md",
    ],
)
@pytest.mark.parametrize("marker", ["[GAP]", "[FALLBACK]", "[PLACEHOLDER]"])
def test_placeholder_leak_guard_rejects_leaked_markers_outside_fences(
    doc_path: str, marker: str
) -> None:
    sync_mod = _load_sync_living_docs()
    facts = {"version": "5.1.0", "level_count": 6, "role_count": 16}
    content = (
        "# Heading\n"
        "```text\n"
        f"Example inside fence: {marker}\n"
        "```\n"
        f"Leaked line with {marker} marker.\n"
    )
    mismatches = sync_mod._check_anti_theater_invariants(doc_path, content, facts)
    leaks = [m for m in mismatches if m["label"] == "anti_theater.placeholder_leak"]
    assert len(leaks) == 1
    assert leaks[0]["file"] == doc_path
    assert leaks[0]["line"] == 5
    assert leaks[0]["found"] == marker


def test_placeholder_leak_guard_ignores_fenced_and_unwatched_docs() -> None:
    sync_mod = _load_sync_living_docs()
    facts = {"version": "5.1.0", "level_count": 6, "role_count": 16}
    fenced_only = "```md\n[GAP] [FALLBACK] [PLACEHOLDER]\n```\n~~~\n[PLACEHOLDER]\n~~~\n"
    assert sync_mod._check_anti_theater_invariants("README.md", fenced_only, facts) == []
    unwatched = "Notes with [GAP] and [PLACEHOLDER]\n"
    assert sync_mod._check_anti_theater_invariants("docs/OTHER.md", unwatched, facts) == []
