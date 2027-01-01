from __future__ import annotations

import subprocess
from pathlib import Path

PR_GATE_BLOOD = Path(__file__).resolve().parents[1] / "fractalpus-native" / "hooks" / "guards_ext_pr_gate.blood"


def test_pr_gate_declares_sibling_worktree_root_resolver() -> None:
    text = PR_GATE_BLOOD.read_text(encoding="utf-8")
    assert "priv fn ge_resolve_sibling_worktree_root(" in text
    assert "ge_canonical_git_common_dir(wt_root)" in text
    assert "ge_canonical_git_common_dir(ws_root)" in text
    assert "ws_common == wt_common" in text
    assert "return .Some(wt_root)" in text


def test_pr_verify_gate_checks_sibling_worktree_before_external_repo() -> None:
    text = PR_GATE_BLOOD.read_text(encoding="utf-8")
    guard_idx = text.index("if ge_resolve_guard_root(event) is .Some(br)")
    sibling_idx = text.index("else if ge_resolve_sibling_worktree_root(event) is .Some(wt_root)")
    ext_idx = text.index("else if ge_resolve_direct_external_repo(event) is .Some(")
    assert guard_idx < sibling_idx < ext_idx


def test_blood_test_uses_native_u8_signature() -> None:
    text = PR_GATE_BLOOD.read_text(encoding="utf-8")
    assert "#[test]" not in text
    assert "@test" not in text
    assert "pub fn test_wo1_sibling_worktree_root_empty_ws() -> u8" in text


def test_sibling_git_worktree_shares_common_dir(tmp_path: Path) -> None:
    main_repo = tmp_path / "main-repo"
    sibling_wt = tmp_path / "main-repo-wt-sniper"
    main_repo.mkdir()

    subprocess.run(["git", "init", "-b", "main"], cwd=main_repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=main_repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=main_repo, check=True)
    (main_repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=main_repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=main_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "worktree", "add", "-b", "sniper/test", str(sibling_wt)],
        cwd=main_repo,
        check=True,
        capture_output=True,
    )

    main_common = subprocess.run(
        ["git", "rev-parse", "--git-common-dir"],
        cwd=main_repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    wt_common = subprocess.run(
        ["git", "rev-parse", "--git-common-dir"],
        cwd=sibling_wt,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    assert (main_repo / main_common).resolve() == Path(wt_common).resolve()
