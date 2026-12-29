"""End-to-end tests for Developer Daily-Drivers SmartScripts (`dev/*`)."""

from __future__ import annotations

import importlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.library.dev_packs import (
    PACK_HANDLERS,
    main,
    run_dev_changelog_draft,
    run_dev_dead_code_sweep,
    run_dev_dependency_audit,
    run_dev_diff_review,
    run_dev_morning_brief,
    run_dev_worktree_sweep,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_DIR = REPO_ROOT / "smartscripts" / "packs" / "dev"
EXPECTED_PACK_IDS = {
    "dev-morning-brief",
    "dev-diff-review",
    "dev-changelog-draft",
    "dev-dead-code-sweep",
    "dev-dependency-audit",
    "dev-worktree-sweep",
}
REQUIRED_ENVELOPE_KEYS = {
    "ok",
    "pack_id",
    "category",
    "cost_tier",
    "repo_root",
    "summary",
    "findings",
    "metrics",
    "markdown",
    "elapsed_ms",
}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        **windows_silent_subprocess_kwargs(),
    )
    return proc


def _init_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev Tester")
    (repo / "README.md").write_text("# Sample Repo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "chore: initial commit")
    return repo


def _assert_envelope(result: dict[str, Any], pack_id: str) -> None:
    assert REQUIRED_ENVELOPE_KEYS.issubset(result.keys())
    assert result["pack_id"] == pack_id
    assert result["category"] == "dev"
    assert result["cost_tier"] == "s0_deterministic"
    assert isinstance(result["elapsed_ms"], (int, float))
    assert result["elapsed_ms"] >= 0
    # Must be JSON-serializable
    json.dumps(result)


def test_declarative_manifests_and_entrypoints() -> None:
    assert EXPECTED_PACK_IDS.issubset(set(PACK_HANDLERS))
    manifest_files = sorted(MANIFEST_DIR.glob("*.smartscript.json"))
    assert len(manifest_files) == 6

    seen_ids: set[str] = set()
    for path in manifest_files:
        data = json.loads(path.read_text(encoding="utf-8"))
        for field in (
            "id",
            "schema_version",
            "category",
            "entrypoint",
            "cost_tier",
            "description",
            "tags",
            "input_schema",
            "stages",
        ):
            assert field in data, f"Missing {field} in {path.name}"
        assert data["schema_version"] == "smartscript.v2"
        assert data["category"] == "dev"
        assert data["cost_tier"] == "s0_deterministic"
        assert isinstance(data["tags"], list) and len(data["tags"]) > 0
        assert isinstance(data["stages"], list) and len(data["stages"]) > 0
        assert isinstance(data["input_schema"], dict)

        pack_id = data["id"]
        seen_ids.add(pack_id)
        assert pack_id in PACK_HANDLERS

        mod_name, fn_name = data["entrypoint"].split(":", 1)
        mod = importlib.import_module(mod_name)
        fn = getattr(mod, fn_name)
        assert callable(fn)
        assert PACK_HANDLERS[pack_id] is fn

    assert seen_ids == EXPECTED_PACK_IDS


def test_dev_morning_brief(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    app_py = repo / "app.py"
    app_py.write_text("def greet():\n    # TODO: add i18n\n    return 'hi'\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "feat: add greet")
    (repo / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")

    result = run_dev_morning_brief(repo_root=repo, since_hours=24)
    _assert_envelope(result, "dev-morning-brief")
    assert result["ok"] is True
    assert result["metrics"]["branch"] == "main"
    assert result["metrics"]["recent_commits"] >= 2
    assert result["metrics"]["dirty_files"] == 1
    assert result["metrics"]["todo_markers"] == 1
    assert "Morning Brief" in result["markdown"]
    assert "TODO" in result["markdown"]


def test_dev_diff_review(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    src = repo / "service.py"
    src.write_text("def existing():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", "service.py")
    _git(repo, "commit", "-m", "feat: add service")

    # Modify source without updating tests, add a synthetic secret pattern and a large file
    synthetic_token = "sk" + "-" + ("A" * 20)
    src.write_text(
        "def existing():\n"
        "    return 1\n\n"
        "def new_handler():\n"
        f"    token = '{synthetic_token}'\n"
        "    return token\n",
        encoding="utf-8",
    )
    big_file = repo / "big_blob.bin"
    big_file.write_bytes(b"x" * (6 * 1024))  # 6 KB

    result = run_dev_diff_review(repo_root=repo, base_ref="HEAD", large_file_kb=4)
    _assert_envelope(result, "dev-diff-review")
    assert result["ok"] is True
    assert result["metrics"]["missing_test_changes"] is True
    assert result["metrics"]["large_files"] == 1
    assert result["metrics"]["potential_secrets"] >= 1

    kinds = {f["kind"] for f in result["findings"]}
    assert "changed_python_symbols" in kinds
    assert "missing_test_changes" in kinds
    assert "large_file" in kinds
    assert "potential_secret" in kinds

    sym_finding = next(f for f in result["findings"] if f["kind"] == "changed_python_symbols")
    assert "new_handler" in sym_finding["symbols"]


def test_dev_changelog_draft(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    _git(repo, "tag", "v0.1.0")

    (repo / "f1.txt").write_text("1\n", encoding="utf-8")
    _git(repo, "add", "f1.txt")
    _git(repo, "commit", "-m", "feat(cli): add morning brief")

    (repo / "f2.txt").write_text("2\n", encoding="utf-8")
    _git(repo, "add", "f2.txt")
    _git(repo, "commit", "-m", "fix: handle empty tags")

    (repo / "f3.txt").write_text("3\n", encoding="utf-8")
    _git(repo, "add", "f3.txt")
    _git(repo, "commit", "-m", "docs: update readme")

    (repo / "f4.txt").write_text("4\n", encoding="utf-8")
    _git(repo, "add", "f4.txt")
    _git(repo, "commit", "-m", "misc non-conventional commit")

    result = run_dev_changelog_draft(repo_root=repo)
    _assert_envelope(result, "dev-changelog-draft")
    assert result["ok"] is True
    assert result["metrics"]["since_ref"] == "v0.1.0"
    assert result["metrics"]["total_commits"] == 4
    counts = result["metrics"]["counts_by_section"]
    assert counts["Features"] == 1
    assert counts["Fixes"] == 1
    assert counts["Docs"] == 1
    assert counts["Other"] == 1
    assert "## Features" in result["markdown"]
    assert "## Fixes" in result["markdown"]
    assert "## Docs" in result["markdown"]


def test_dev_dead_code_sweep(tmp_path: Path) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "sample.py").write_text(
        "from __future__ import annotations\n"
        "import os\n"
        "import sys  # noqa: F401\n"
        "import json\n\n"
        "__all__ = ['json', 'public_fn']\n\n"
        "def _used_helper():\n"
        "    return 42\n\n"
        "def _unused_helper():\n"
        "    return 0\n\n"
        "def __dunder_ok__():\n"
        "    return 1\n\n"
        "def public_fn():\n"
        "    return _used_helper()\n",
        encoding="utf-8",
    )
    # Skipped directory should not be scanned
    skipped = tmp_path / "venv"
    skipped.mkdir()
    (skipped / "ignored.py").write_text("import math\n", encoding="utf-8")

    result = run_dev_dead_code_sweep(repo_root=tmp_path, target_dir=".")
    _assert_envelope(result, "dev-dead-code-sweep")
    assert result["ok"] is True
    assert result["metrics"]["files_scanned"] == 1
    assert result["metrics"]["unused_imports"] == 1
    assert result["metrics"]["unused_private_functions"] == 1

    symbols = {(f["kind"], f["symbol"]) for f in result["findings"]}
    assert ("unused_import", "os") in symbols
    assert ("unused_private_function", "_unused_helper") in symbols
    assert ("unused_import", "sys") not in symbols
    assert ("unused_import", "json") not in symbols
    assert ("unused_private_function", "__dunder_ok__") not in symbols


def test_dev_dependency_audit(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nlicense = "MIT"\n'
        'dependencies = ["requests>=2.31", "click"]\n',
        encoding="utf-8",
    )
    (tmp_path / "uv.lock").write_text("# lock\n", encoding="utf-8")
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "name": "demo-web",
                "license": "Apache-2.0",
                "dependencies": {"react": "^18.0.0", "left-pad": "*"},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "demo-rs"\nlicense = "MIT"\n\n[dependencies]\nserde = "1.0"\n',
        encoding="utf-8",
    )
    (tmp_path / "go.mod").write_text(
        "module example.com/demo\n\ngo 1.22\n\nrequire (\n\tgolang.org/x/sync v0.7.0\n)\n",
        encoding="utf-8",
    )
    (tmp_path / "go.sum").write_text("", encoding="utf-8")

    result = run_dev_dependency_audit(repo_root=tmp_path)
    _assert_envelope(result, "dev-dependency-audit")
    assert result["ok"] is True
    assert set(result["metrics"]["ecosystems_detected"]) == {"python", "node", "rust", "go"}
    ecos = result["metrics"]["ecosystems"]
    assert ecos["python"]["has_lockfile"] is True
    assert ecos["python"]["license"] == "MIT"
    assert "click" in ecos["python"]["unpinned"]
    assert ecos["node"]["has_lockfile"] is False
    assert ecos["node"]["unpinned"] == ["left-pad@*"]
    assert ecos["rust"]["dependency_count"] == 1
    assert ecos["go"]["has_lockfile"] is True


def test_dev_worktree_sweep_dry_run_and_apply(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)

    # 1. Clean merged linked worktree (eligible for removal)
    _git(repo, "checkout", "-b", "feat/merged-clean")
    (repo / "merged.txt").write_text("merged\n", encoding="utf-8")
    _git(repo, "add", "merged.txt")
    _git(repo, "commit", "-m", "feat: merged clean")
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "feat/merged-clean", "-m", "merge feat/merged-clean")

    # 2. Dirty merged linked worktree (must be preserved)
    _git(repo, "branch", "feat/merged-dirty", "main")

    # 3. Clean unmerged linked worktree (must be preserved)
    _git(repo, "checkout", "-b", "feat/unmerged-clean")
    (repo / "unmerged.txt").write_text("unmerged\n", encoding="utf-8")
    _git(repo, "add", "unmerged.txt")
    _git(repo, "commit", "-m", "feat: unmerged")
    _git(repo, "checkout", "main")

    wt_merged_clean = tmp_path / "wt-merged-clean"
    wt_merged_dirty = tmp_path / "wt-merged-dirty"
    wt_unmerged_clean = tmp_path / "wt-unmerged-clean"

    _git(repo, "worktree", "add", str(wt_merged_clean), "feat/merged-clean")
    _git(repo, "worktree", "add", str(wt_merged_dirty), "feat/merged-dirty")
    _git(repo, "worktree", "add", str(wt_unmerged_clean), "feat/unmerged-clean")
    (wt_merged_dirty / "dirty.txt").write_text("dirty\n", encoding="utf-8")

    # Default dry-run preserves all worktrees
    dry_res = run_dev_worktree_sweep(repo_root=repo)
    _assert_envelope(dry_res, "dev-worktree-sweep")
    assert dry_res["ok"] is True
    assert dry_res["metrics"]["dry_run"] is True
    assert dry_res["metrics"]["eligible_candidates"] == 1
    assert dry_res["metrics"]["removed_count"] == 0
    assert wt_merged_clean.exists()

    # apply=True removes ONLY the clean, merged, non-primary linked worktree
    apply_res = run_dev_worktree_sweep(repo_root=repo, apply=True)
    _assert_envelope(apply_res, "dev-worktree-sweep")
    assert apply_res["ok"] is True
    assert apply_res["metrics"]["apply"] is True
    assert apply_res["metrics"]["removed_count"] == 1
    assert not wt_merged_clean.exists()
    assert wt_merged_dirty.exists()
    assert wt_unmerged_clean.exists()
    assert repo.exists()


def test_cli_main_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _init_git_repo(tmp_path)
    exit_code = main(["dev-morning-brief", "--repo-root", str(repo), "--json"])
    assert exit_code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    _assert_envelope(payload, "dev-morning-brief")
    assert payload["ok"] is True
