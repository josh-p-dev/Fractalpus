"""Behavioral tests for Rev 60 Law 1 one-pass-per-PR Shift-Left Astra gate."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest


def _load_guard():
    repo_root = Path(__file__).resolve().parents[1]
    hook_path = repo_root / "hooks" / "guard_universal_safety.py"
    spec = importlib.util.spec_from_file_location("guard_universal_safety_rev60", hook_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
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


def _init_repo_with_feature_commit(tmp_path: Path) -> tuple[Path, str, str]:
    """Create a real git repo with origin/main and a feature commit (>30 LOC)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "README.md").write_text("# base\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial")
    base_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", base_sha)

    _git(repo, "checkout", "-b", "feat/rev60-test")
    lines = [f"def fn_{i}() -> int:\n    return {i}\n" for i in range(25)]
    (repo / "module.py").write_text("\n".join(lines), encoding="utf-8")
    _git(repo, "add", "module.py")
    _git(repo, "commit", "-m", "feat: pass 1 code")
    sha1 = _git(repo, "rev-parse", "HEAD")
    return repo, base_sha, sha1


def _write_pre_pr_receipt(repo: Path, head_sha: str) -> None:
    receipt_dir = repo / ".ops" / "pre_pr_receipts"
    receipt_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "head_sha": head_sha,
        "all_passed": True,
        "timestamp_utc": "2026-12-27T12:00:00Z",
    }
    (receipt_dir / f"{head_sha}.json").write_text(json.dumps(payload), encoding="utf-8")


def _write_astra_receipt(
    repo: Path,
    head_sha: str,
    base_sha: str,
    *,
    verdict: str,
    p0_count: int,
    p1_count: int,
    base_ref: str = "origin/main",
) -> None:
    receipt_dir = repo / ".ops" / "pre_pr_receipts"
    receipt_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "head_sha": head_sha,
        "base_sha": base_sha,
        "merge_base_sha": base_sha,
        "base_ref": base_ref,
        "verdict": verdict,
        "p0_count": p0_count,
        "p1_count": p1_count,
        "timestamp_utc": "2026-12-27T12:01:00Z",
    }
    (receipt_dir / f"{head_sha}.astra.json").write_text(json.dumps(payload), encoding="utf-8")


def _check_pr_create(guard, repo: Path, *, base: str | None = None) -> str | None:
    rails = {"block_unverified_pr_create": True, "require_shift_left_astra": True}
    cfg = {
        "pre_pr": {
            "require_shift_left_astra": True,
            "require_shift_left_astra_strict": True,
            "shift_left_astra_min_code_loc": 30,
        }
    }
    cmd = (
        f"gh pr create --base {base} --title 'Test PR' --body 'Test body'"
        if base is not None
        else "gh pr create --title 'Test PR' --body 'Test body'"
    )
    return guard._check_pre_pr_receipt_guard(
        cmd,
        str(repo),
        rails,
        cfg,
    )


def test_case_a_zero_astra_passes_blocked(tmp_path: Path) -> None:
    guard = _load_guard()
    repo, _base_sha, sha1 = _init_repo_with_feature_commit(tmp_path)
    _write_pre_pr_receipt(repo, sha1)

    res = _check_pr_create(guard, repo)
    assert res is not None
    assert "Blocked" in res
    assert "missing" in res


def test_case_b_exact_head_pass1_clean_allowed(tmp_path: Path) -> None:
    guard = _load_guard()
    repo, base_sha, sha1 = _init_repo_with_feature_commit(tmp_path)
    _write_pre_pr_receipt(repo, sha1)
    _write_astra_receipt(repo, sha1, base_sha, verdict="PASS", p0_count=0, p1_count=0)

    res = _check_pr_create(guard, repo)
    assert res is None


def test_case_c_exact_head_pass1_p1_without_cure_commit_blocked(tmp_path: Path) -> None:
    guard = _load_guard()
    repo, base_sha, sha1 = _init_repo_with_feature_commit(tmp_path)
    _write_pre_pr_receipt(repo, sha1)
    _write_astra_receipt(repo, sha1, base_sha, verdict="FAIL", p0_count=0, p1_count=2)

    res = _check_pr_create(guard, repo)
    assert res is not None
    assert "Blocked" in res


def test_case_d_ancestor_pass1_p1_plus_cure_commit_allowed(tmp_path: Path) -> None:
    guard = _load_guard()
    repo, base_sha, sha1 = _init_repo_with_feature_commit(tmp_path)
    _write_astra_receipt(repo, sha1, base_sha, verdict="FAIL", p0_count=0, p1_count=2)

    # Commit cure on SHA_2 with exact-HEAD pre-pr-verify receipt, NO Pass-2 .astra.json.
    (repo / "module.py").write_text(
        (repo / "module.py").read_text(encoding="utf-8") + "\n# cured P1 findings\n",
        encoding="utf-8",
    )
    _git(repo, "add", "module.py")
    _git(repo, "commit", "-m", "fix: cure pass 1 P1 findings")
    sha2 = _git(repo, "rev-parse", "HEAD")
    _write_pre_pr_receipt(repo, sha2)

    res = _check_pr_create(guard, repo)
    assert res is None


def test_case_e_ancestor_pass1_p0_without_recheck_blocked(tmp_path: Path) -> None:
    guard = _load_guard()
    repo, base_sha, sha1 = _init_repo_with_feature_commit(tmp_path)
    _write_astra_receipt(repo, sha1, base_sha, verdict="FAIL", p0_count=1, p1_count=0)

    (repo / "module.py").write_text(
        (repo / "module.py").read_text(encoding="utf-8") + "\n# attempted P0 fix\n",
        encoding="utf-8",
    )
    _git(repo, "add", "module.py")
    _git(repo, "commit", "-m", "fix: attempted P0 cure")
    sha2 = _git(repo, "rev-parse", "HEAD")
    _write_pre_pr_receipt(repo, sha2)

    res = _check_pr_create(guard, repo)
    assert res is not None
    assert "Blocked" in res
    assert "p0_count>0" in res


def test_case_f_pass2_exact_head_p0_zero_p1_nonzero_with_prior_ancestor_allowed(tmp_path: Path) -> None:
    guard = _load_guard()
    repo, base_sha, sha1 = _init_repo_with_feature_commit(tmp_path)
    _write_astra_receipt(repo, sha1, base_sha, verdict="FAIL", p0_count=1, p1_count=1)

    (repo / "module.py").write_text(
        (repo / "module.py").read_text(encoding="utf-8") + "\n# cured P0\n",
        encoding="utf-8",
    )
    _git(repo, "add", "module.py")
    _git(repo, "commit", "-m", "fix: cure P0")
    sha2 = _git(repo, "rev-parse", "HEAD")
    _write_pre_pr_receipt(repo, sha2)
    # Pass 2 confirmed p0_count == 0 even if a new P1 was raised â€” never trap on Pass 2+ P1s.
    _write_astra_receipt(repo, sha2, base_sha, verdict="FAIL", p0_count=0, p1_count=1)

    res = _check_pr_create(guard, repo)
    assert res is None


def test_timeout_or_errored_fail_receipt_never_confirms_p0(tmp_path: Path) -> None:
    guard = _load_guard()
    repo, base_sha, sha1 = _init_repo_with_feature_commit(tmp_path)
    _write_astra_receipt(repo, sha1, base_sha, verdict="FAIL", p0_count=1, p1_count=0)

    (repo / "module.py").write_text(
        (repo / "module.py").read_text(encoding="utf-8") + "\n# attempted fix\n",
        encoding="utf-8",
    )
    _git(repo, "add", "module.py")
    _git(repo, "commit", "-m", "fix: attempted P0 fix")
    sha2 = _git(repo, "rev-parse", "HEAD")
    _write_pre_pr_receipt(repo, sha2)

    # Timed-out audit on SHA_2 writes verdict=FAIL, p0_count=0, p1_count=0, exit_code=124.
    receipt_path = repo / ".ops" / "pre_pr_receipts" / f"{sha2}.astra.json"
    receipt_path.write_text(
        json.dumps(
            {
                "head_sha": sha2,
                "base_sha": base_sha,
                "merge_base_sha": base_sha,
                "base_ref": "origin/main",
                "verdict": "FAIL",
                "p0_count": 0,
                "p1_count": 0,
                "exit_code": 124,
                "timestamp_utc": "2026-12-27T12:02:00Z",
            }
        ),
        encoding="utf-8",
    )
    res = _check_pr_create(guard, repo)
    assert res is not None
    assert "Blocked" in res


def test_clean_sibling_branch_cannot_override_unresolved_p0(tmp_path: Path) -> None:
    guard = _load_guard()
    repo, base_sha, sha_p0 = _init_repo_with_feature_commit(tmp_path)
    _write_astra_receipt(repo, sha_p0, base_sha, verdict="FAIL", p0_count=1, p1_count=0)

    # Create a sibling branch from base_sha and advance origin/main to N before auditing sibling.
    _git(repo, "checkout", "-b", "feat/sibling", base_sha)
    (repo / "sibling.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "sibling.py")
    _git(repo, "commit", "-m", "feat: clean sibling")
    sha_sibling = _git(repo, "rev-parse", "HEAD")

    # Advance main / origin/main to N without changing merge base M.
    _git(repo, "checkout", "main")
    (repo / "unrelated_main.txt").write_text("advance main\n", encoding="utf-8")
    _git(repo, "add", "unrelated_main.txt")
    _git(repo, "commit", "-m", "chore: advance main to N")
    advanced_base_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", advanced_base_sha)

    _git(repo, "checkout", "feat/sibling")
    receipt_dir = repo / ".ops" / "pre_pr_receipts"
    (receipt_dir / f"{sha_sibling}.astra.json").write_text(
        json.dumps(
            {
                "head_sha": sha_sibling,
                "base_sha": advanced_base_sha,
                "merge_base_sha": base_sha,
                "base_ref": "origin/main",
                "verdict": "PASS",
                "p0_count": 0,
                "p1_count": 0,
                "timestamp_utc": "2026-12-27T12:02:00Z",
            }
        ),
        encoding="utf-8",
    )

    # Merge the P0-bearing branch (audited against M) into the clean sibling (audited against N).
    _git(repo, "merge", "--no-ff", "feat/rev60-test", "-m", "merge p0 branch")
    merge_sha = _git(repo, "rev-parse", "HEAD")
    _write_pre_pr_receipt(repo, merge_sha)

    # Both implicit base and explicit --base main must retain the unresolved P0.
    res_implicit = _check_pr_create(guard, repo)
    assert res_implicit is not None
    assert "Blocked" in res_implicit
    assert "p0_count>0" in res_implicit

    res_explicit = _check_pr_create(guard, repo, base="main")
    assert res_explicit is not None
    assert "Blocked" in res_explicit
    assert "p0_count>0" in res_explicit


def test_partial_timeout_production_serialized_receipt_never_confirms_p0(tmp_path: Path) -> None:
    from fractalpus.astra_pool.dispatcher import (
        build_review_disposition,
        parse_astra_audit_report,
        write_astra_pre_pr_receipt,
    )

    guard = _load_guard()
    repo, base_sha, sha1 = _init_repo_with_feature_commit(tmp_path)
    _write_astra_receipt(repo, sha1, base_sha, verdict="FAIL", p0_count=1, p1_count=0)

    (repo / "module.py").write_text(
        (repo / "module.py").read_text(encoding="utf-8") + "\n# attempted P0 fix\n",
        encoding="utf-8",
    )
    _git(repo, "add", "module.py")
    _git(repo, "commit", "-m", "fix: attempted P0 fix")
    sha2 = _git(repo, "rev-parse", "HEAD")
    _write_pre_pr_receipt(repo, sha2)

    # Run the real production parser + disposition builder + receipt writer on partial P1 timeout.
    partial_report = "Verdict: FAIL\n\n1. [P1] Partial finding emitted before timeout\n"
    parsed = parse_astra_audit_report(partial_report, exit_code=124)
    assert parsed["verdict"] == "FAIL"
    assert parsed["p0_count"] == 0
    assert parsed["p1_count"] == 1
    disposition = build_review_disposition(
        pr_id="#2717",
        reviewed_sha=sha2,
        base_sha=base_sha,
        merge_base_sha=base_sha,
        base_ref="origin/main",
        parsed=parsed,
        exit_code=124,
        error="timeout",
    )
    assert disposition["exit_code"] == 124
    assert disposition["timed_out"] is True
    assert disposition["error"] == "timeout"

    receipt_path = write_astra_pre_pr_receipt(
        repo,
        head_sha=sha2,
        base_sha=base_sha,
        merge_base_sha=base_sha,
        base_ref="origin/main",
        parsed=parsed,
        review_disposition=disposition,
    )
    written = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert written["exit_code"] == 124
    assert written["timed_out"] is True
    assert written["review_disposition"]["error"] == "timeout"

    res = _check_pr_create(guard, repo)
    assert res is not None
    assert "Blocked" in res

    # Legacy receipt shape (only nested review_disposition.error, no top-level exit_code/timed_out/error)
    # must ALSO be blocked fail-closed.
    legacy = {k: v for k, v in written.items() if k not in ("exit_code", "timed_out", "error")}
    legacy["review_disposition"] = {
        k: v for k, v in written["review_disposition"].items() if k not in ("exit_code", "timed_out")
    }
    receipt_path.write_text(json.dumps(legacy), encoding="utf-8")
    res_legacy = _check_pr_create(guard, repo)
    assert res_legacy is not None
    assert "Blocked" in res_legacy
    assert "review_disposition" in res_legacy


def test_unresolved_p0_beyond_200_commits_still_blocks(tmp_path: Path) -> None:
    guard = _load_guard()
    repo, base_sha, sha_p0 = _init_repo_with_feature_commit(tmp_path)
    _write_astra_receipt(repo, sha_p0, base_sha, verdict="FAIL", p0_count=1, p1_count=0)

    # Add 201 intervening commits on top of sha_p0 using fast git commit-tree so P0 is >200 commits deep.
    tree_sha = _git(repo, "rev-parse", "HEAD^{tree}")
    parent = sha_p0
    for i in range(201):
        parent = _git(repo, "commit-tree", tree_sha, "-p", parent, "-m", f"chore: intervening {i}")
    _git(repo, "update-ref", "refs/heads/feat/rev60-test", parent)

    # Clean sibling branch merged with the 202-commit P0 branch.
    _git(repo, "checkout", "-b", "feat/sibling", base_sha)
    (repo / "sibling.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "sibling.py")
    _git(repo, "commit", "-m", "feat: clean sibling")
    sha_sibling = _git(repo, "rev-parse", "HEAD")
    _write_astra_receipt(repo, sha_sibling, base_sha, verdict="PASS", p0_count=0, p1_count=0)

    _git(repo, "merge", "--no-ff", "feat/rev60-test", "-m", "merge deep p0 branch")
    merge_sha = _git(repo, "rev-parse", "HEAD")
    _write_pre_pr_receipt(repo, merge_sha)

    res = _check_pr_create(guard, repo)
    assert res is not None
    assert "Blocked" in res
    assert "p0_count>0" in res


def test_sibling_only_clean_audit_cannot_satisfy_feature_pr_approval(tmp_path: Path) -> None:
    guard = _load_guard()
    repo, base_sha, _sha_feature = _init_repo_with_feature_commit(tmp_path)

    # Create a tiny sibling branch with a valid PASS receipt.
    _git(repo, "checkout", "-b", "feat/sibling", base_sha)
    (repo / "sibling.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "sibling.py")
    _git(repo, "commit", "-m", "feat: audited one-line sibling")
    sha_sibling = _git(repo, "rev-parse", "HEAD")
    _write_astra_receipt(repo, sha_sibling, base_sha, verdict="PASS", p0_count=0, p1_count=0)

    # Merge the audited sibling INTO the unaudited feature branch (first-parent = feature).
    _git(repo, "checkout", "feat/rev60-test")
    _git(repo, "merge", "--no-ff", "feat/sibling", "-m", "merge audited sibling")
    merge_sha = _git(repo, "rev-parse", "HEAD")
    _write_pre_pr_receipt(repo, merge_sha)

    res = _check_pr_create(guard, repo)
    assert res is not None
    assert "Blocked" in res
    assert "missing" in res

    # Even if HEAD gets a Pass-2 p0=0/p1=1 receipt, a sibling-only prior receipt must NOT waive P1s.
    _write_astra_receipt(repo, merge_sha, base_sha, verdict="FAIL", p0_count=0, p1_count=1)
    res_p1 = _check_pr_create(guard, repo)
    assert res_p1 is not None
    assert "Blocked" in res_p1


def test_merge_base_advancement_preserves_p0(tmp_path: Path) -> None:
    guard = _load_guard()
    repo, old, bad = _init_repo_with_feature_commit(tmp_path)
    _write_astra_receipt(repo, bad, old, verdict="FAIL", p0_count=1, p1_count=0)
    _git(repo, "checkout", "main")
    _git(repo, "commit", "--allow-empty", "-m", "advance main")
    new = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", new)
    _git(repo, "checkout", "-b", "sibling")
    _git(repo, "commit", "--allow-empty", "-m", "sibling")
    clean = _git(repo, "rev-parse", "HEAD")
    _write_astra_receipt(repo, clean, new, verdict="PASS", p0_count=0, p1_count=0)
    _git(repo, "merge", "--no-ff", bad, "-m", "merge feature")
    head = _git(repo, "rev-parse", "HEAD")
    _write_pre_pr_receipt(repo, head)
    for target in (None, "main"):
        assert "unresolved" in (_check_pr_create(guard, repo, base=target) or "")
    _write_astra_receipt(repo, head, new, verdict="PASS", p0_count=0, p1_count=0)
    assert _check_pr_create(guard, repo) is None


def test_rebased_p0_cannot_borrow_pass_from_new_parent(tmp_path: Path) -> None:
    guard = _load_guard()
    repo, old, bad = _init_repo_with_feature_commit(tmp_path)
    _write_astra_receipt(repo, bad, old, verdict="FAIL", p0_count=1, p1_count=0)
    _git(repo, "checkout", "main")
    _git(repo, "commit", "--allow-empty", "-m", "advance main")
    new = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", new)
    _git(repo, "checkout", "-b", "reviewed")
    _git(repo, "commit", "--allow-empty", "-m", "reviewed parent")
    parent = _git(repo, "rev-parse", "HEAD")
    _write_astra_receipt(repo, parent, new, verdict="PASS", p0_count=0, p1_count=0)
    _git(repo, "checkout", "feat/rev60-test")
    _git(repo, "rebase", "reviewed")
    head = _git(repo, "rev-parse", "HEAD")
    assert head != bad
    _write_pre_pr_receipt(repo, head)
    assert "pre-rebase P0" in (_check_pr_create(guard, repo) or "")
    _git(repo, "checkout", "-b", "after-rebase")
    assert "pre-rebase P0" in (_check_pr_create(guard, repo) or "")
    _write_astra_receipt(repo, head, new, verdict="PASS", p0_count=0, p1_count=0)
    _git(repo, "commit", "--allow-empty", "-m", "follow-up")
    _write_pre_pr_receipt(repo, _git(repo, "rev-parse", "HEAD"))
    assert _check_pr_create(guard, repo) is None


@pytest.mark.parametrize("prior_p0", [0, 1])
def test_timeout_preserves_p0_but_invalidates_pass(tmp_path: Path, prior_p0: int) -> None:
    from fractalpus.astra_pool.dispatcher import write_astra_pre_pr_receipt

    repo, base, head = _init_repo_with_feature_commit(tmp_path)
    _write_astra_receipt(repo, head, base, verdict="FAIL" if prior_p0 else "PASS", p0_count=prior_p0, p1_count=0)
    path = write_astra_pre_pr_receipt(
        repo, head_sha=head, base_sha=base, base_ref="origin/main",
        parsed={"verdict": "FAIL", "p1_count": 1}, exit_code=124,
    )
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["p0_count"] == prior_p0
    if not prior_p0:
        assert saved["timed_out"]


@pytest.mark.parametrize("report", [
    "Verdict: FAIL\n[P1] Cannot read git diff",
    "Verdict: ERROR\n[P1] Partial",
    "Verdict: FAIL\n[P1] git diff origin/main...HEAD -- failed with exit code 128",
    "Verdict: PASS\ndiff_verified: false",
])
def test_exit_zero_incomplete_review_cannot_confirm(tmp_path: Path, report: str) -> None:
    from fractalpus.astra_pool.dispatcher import parse_astra_audit_report, write_astra_pre_pr_receipt

    repo, base, bad = _init_repo_with_feature_commit(tmp_path)
    _write_astra_receipt(repo, bad, base, verdict="FAIL", p0_count=1, p1_count=0)
    _git(repo, "commit", "--allow-empty", "-m", "retry")
    head = _git(repo, "rev-parse", "HEAD")
    _write_pre_pr_receipt(repo, head)
    write_astra_pre_pr_receipt(
        repo, head_sha=head, base_sha=base, base_ref="origin/main",
        parsed=parse_astra_audit_report(report), exit_code=0,
    )
    assert "audit execution" in (_check_pr_create(_load_guard(), repo) or "")


@pytest.mark.parametrize("root_p0", [False, True])
def test_conflicting_paths_cannot_self_confirm(tmp_path: Path, root_p0: bool) -> None:
    guard = _load_guard()
    repo, base, head = _init_repo_with_feature_commit(tmp_path)
    cfg_path = repo / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps(
            {
                "pre_pr": {
                    "require_shift_left_astra": True,
                    "require_shift_left_astra_strict": True,
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )
    sub = repo / "sub"
    bad, good = (repo, sub) if root_p0 else (sub, repo)
    _write_astra_receipt(bad, head, base, verdict="FAIL", p0_count=1, p1_count=0)
    _write_astra_receipt(good, head, base, verdict="PASS", p0_count=0, p1_count=0)
    _write_pre_pr_receipt(repo, head)
    assert "p0_count" in (_check_pr_create(guard, sub) or "")
    _git(repo, "commit", "--allow-empty", "-m", "follow-up")
    _write_pre_pr_receipt(repo, _git(repo, "rev-parse", "HEAD"))
    assert "unresolved" in (_check_pr_create(guard, sub) or "")


def test_explicit_unverified_diff_blocks_receipt() -> None:
    guard = _load_guard()
    assert guard._astra_execution_error({"diff_verified": False})
    assert guard._astra_execution_error({"review_disposition": {"diff_verified": False}})


def test_pass_can_discuss_unreadable_diff() -> None:
    from fractalpus.astra_pool.dispatcher import parse_astra_audit_report

    parsed = parse_astra_audit_report("Verdict: PASS\nRegression tests cover unreadable diff handling.")
    assert parsed["verdict"] == "PASS" and "error" not in parsed


def test_timeout_serializes_with_p0_writer(tmp_path: Path) -> None:
    from fractalpus.astra_pool.dispatcher import write_astra_pre_pr_receipt

    head, base = "a" * 40, "b" * 40
    staged = write_astra_pre_pr_receipt(
        tmp_path / "staging", head_sha=head, base_sha=base, base_ref="",
        parsed={"verdict": "FAIL", "p0_count": 1},
    )
    evidence = staged.read_bytes()
    path = tmp_path / ".ops/pre_pr_receipts" / staged.name
    path.parent.mkdir(parents=True)
    child = """
import sys
from pathlib import Path
from fractalpus.astra_pool.dispatcher import write_astra_pre_pr_receipt

print("ready", flush=True)
write_astra_pre_pr_receipt(
    Path(sys.argv[1]), head_sha=sys.argv[2], base_sha=sys.argv[3], base_ref="",
    parsed={"verdict": "FAIL"}, exit_code=124,
)
"""
    with path.with_suffix(".lock").open("w+b") as lock:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)

        args = [sys.executable, "-c", child, str(tmp_path), head, base]
        with subprocess.Popen(args, stdout=subprocess.PIPE, text=True) as writer:
            try:
                assert writer.stdout.readline().strip() == "ready"
                with pytest.raises(subprocess.TimeoutExpired):
                    writer.wait(timeout=0.5)
                assert not path.exists()
                # Publish while the timeout is waiting so a stale read would lose the P0.
                staged.replace(path)
                lock.close()
                assert writer.wait(timeout=15) == 0
            finally:
                if writer.poll() is None:
                    writer.kill()

    assert path.read_bytes() == evidence
