"""Focused unit tests for `hooks/session_start.py` CURRENT.md staleness & boundary truncation."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SESSION_START_PATH = REPO_ROOT / "hooks" / "session_start.py"


def _load_session_start():
    spec = importlib.util.spec_from_file_location("session_start_current_test", SESSION_START_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_parse_current_baseline_sha_comment_and_main_at() -> None:
    ss = _load_session_start()
    assert ss.parse_current_baseline_sha("<!-- fractalpus:baseline=abc1234 -->\n# Board") == "abc1234"
    assert ss.parse_current_baseline_sha("Baseline: main @ deadbeef1234\n# Board") == "deadbeef1234"
    assert ss.parse_current_baseline_sha("# Board\nNo baseline here.") is None


def test_staleness_banner_prepended_when_behind_head(tmp_path: Path) -> None:
    ss = _load_session_start()
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "base commit")
    base_sha = _git(repo, "rev-parse", "--short", "HEAD")

    # Advance 2 commits ahead of baseline
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "commit", "-am", "second commit")
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    _git(repo, "commit", "-am", "third commit")

    body = f"<!-- fractalpus:baseline={base_sha} -->\n# Status\nAll good."
    banner = ss._get_current_staleness_banner(repo, body)
    assert "[STALE: 2 commits behind HEAD]" in banner
    assert "third commit" in banner
    assert "second commit" in banner


def test_staleness_banner_empty_when_at_head(tmp_path: Path) -> None:
    ss = _load_session_start()
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "base commit")
    head_sha = _git(repo, "rev-parse", "HEAD")

    body = f"Baseline: main @ {head_sha}\n# Status\nFresh."
    assert ss._get_current_staleness_banner(repo, body) == ""


def test_truncate_current_md_no_mid_word_slice() -> None:
    ss = _load_session_start()
    body = "# Section One\nalpha beta gamma\n\n## Section Two\nunavailable word should never be sliced\n"
    truncated = ss._truncate_current_md(body, 55, "CURRENT.md")
    assert "...[truncated at 55 chars; read `CURRENT.md` directly]" in truncated
    assert "unava" not in truncated
    assert "# Section One" in truncated


def test_truncate_current_md_preserves_bottom_guardrails() -> None:
    ss = _load_session_start()
    filler = "\n".join(f"- item {i}: status nominal" for i in range(1, 40))
    guardrails = "## Guardrails\n- NEVER touch production DB directly\n- Always run unit tests"
    body = f"# Mission\n{filler}\n\n{guardrails}"
    truncated = ss._truncate_current_md(body, 320, "CURRENT.md")
    assert "...[truncated at 320 chars; read `CURRENT.md` directly]" in truncated
    assert "## Guardrails" in truncated
    assert "NEVER touch production DB directly" in truncated
    assert "Always run unit tests" in truncated
