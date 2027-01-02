"""Behavioral regression tests for `pr_verify_gate.require_create_receipt` in guard_universal_safety."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hooks import guard_universal_safety

_REPO_ROOT = Path(__file__).resolve().parents[1]
_GUARD_SCRIPT = _REPO_ROOT / "hooks" / "guard_universal_safety.py"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return proc.stdout.strip()


def _init_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "feature")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.invalid")
    head_sha = _git(path, "commit-tree", _git(path, "write-tree"), "-m", "init")
    _git(path, "update-ref", "HEAD", head_sha)
    return head_sha


def _write_ops_config(repo: Path, payload: dict) -> None:
    cfg_path = repo / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")


@pytest.fixture(autouse=True)
def _isolate_guard_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("FRACTALPUS_SKIP_PRE_PR_GATE", raising=False)
    monkeypatch.delenv("FRACTALPUS_CONFIG", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT", raising=False)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no-such-user-config.json"))


def test_pr_verify_gate_false_allows_without_receipt(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write_ops_config(repo, {"pr_verify_gate": {"require_create_receipt": False}})

    res = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(repo))
    assert res["decision"] == "allow", res


@pytest.mark.parametrize(
    "config_payload",
    [
        {"pr_verify_gate": {"require_create_receipt": True}},
        {"pr_verify_gate": {"require_receipt": True}},
        {
            "pr_verify_gate": {
                "require_create_receipt": False,
                "require_receipt": True,
            }
        },
        {"bon_mav": {"require_create_receipt": True}},
        {"bon_mav": {"require_receipt": True}},
        {
            "pr_verify_gate": {"require_create_receipt": False},
            "bon_mav": {"require_create_receipt": True},
        },
    ],
)
def test_require_create_receipt_explicit_true_blocks_without_receipt(
    tmp_path: Path, config_payload: dict
) -> None:
    repo = tmp_path / "repo"
    head_sha = _init_repo(repo)
    _write_ops_config(repo, config_payload)

    res = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(repo))
    assert res["decision"] == "deny", res
    assert head_sha[:8] in res["reason"]
    assert "pre-pr-verify" in res["reason"]

    # Valid receipt allows creation when explicitly required.
    receipts_dir = repo / ".ops" / "pre_pr_receipts"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    (receipts_dir / f"{head_sha}.json").write_text(
        json.dumps(
            {
                "head_sha": head_sha,
                "timestamp_utc": "2026-12-28T09:00:00Z",
                "all_passed": True,
                "executed_checks": 1,
            }
        ),
        encoding="utf-8",
    )
    res_ok = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(repo))
    assert res_ok["decision"] == "allow", res_ok


def test_unconfigured_downstream_repo_with_large_diff_allows_without_receipts(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    _git(repo, "branch", "main", base_sha)

    feature_file = repo / "feature.py"
    feature_file.write_text("x = 1\n" * 40, encoding="utf-8")
    _git(repo, "add", "--", "feature.py")
    code_sha = _git(repo, "commit-tree", _git(repo, "write-tree"), "-p", "HEAD", "-m", "feat")
    _git(repo, "update-ref", "HEAD", code_sha)

    res = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(repo))
    assert res["decision"] == "allow", res


def test_explicit_astra_skips_gracefully_when_codex_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    _git(repo, "branch", "main", base_sha)
    _write_ops_config(repo, {"pre_pr": {"require_shift_left_astra": True}})

    feature_file = repo / "feature.py"
    feature_file.write_text("x = 1\n" * 40, encoding="utf-8")
    _git(repo, "add", "--", "feature.py")
    code_sha = _git(repo, "commit-tree", _git(repo, "write-tree"), "-p", "HEAD", "-m", "feat")
    _git(repo, "update-ref", "HEAD", code_sha)

    monkeypatch.setattr(guard_universal_safety.shutil, "which", lambda _name: None)
    res = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(repo))
    assert res["decision"] == "allow", res


def test_explicit_astra_strict_denies_when_codex_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    _git(repo, "branch", "main", base_sha)
    _write_ops_config(
        repo,
        {
            "pre_pr": {
                "require_shift_left_astra": True,
                "require_shift_left_astra_strict": True,
            }
        },
    )

    feature_file = repo / "feature.py"
    feature_file.write_text("x = 1\n" * 40, encoding="utf-8")
    _git(repo, "add", "--", "feature.py")
    code_sha = _git(repo, "commit-tree", _git(repo, "write-tree"), "-p", "HEAD", "-m", "feat")
    _git(repo, "update-ref", "HEAD", code_sha)

    monkeypatch.setattr(guard_universal_safety.shutil, "which", lambda _name: None)
    res = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(repo))
    assert res["decision"] == "deny", res
    assert f"{code_sha}.astra.json" in res["reason"]


def test_explicit_astra_enforced_when_codex_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    _git(repo, "branch", "main", base_sha)
    _write_ops_config(repo, {"pre_pr": {"require_shift_left_astra": True}})

    feature_file = repo / "feature.py"
    feature_file.write_text("x = 1\n" * 40, encoding="utf-8")
    _git(repo, "add", "--", "feature.py")
    code_sha = _git(repo, "commit-tree", _git(repo, "write-tree"), "-p", "HEAD", "-m", "feat")
    _git(repo, "update-ref", "HEAD", code_sha)

    monkeypatch.setattr(
        guard_universal_safety.shutil,
        "which",
        lambda name: "/usr/bin/codex" if "codex" in name.lower() else None,
    )
    res_deny = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(repo))
    assert res_deny["decision"] == "deny", res_deny
    assert f"{code_sha}.astra.json" in res_deny["reason"]

    receipts_dir = repo / ".ops" / "pre_pr_receipts"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    (receipts_dir / f"{code_sha}.astra.json").write_text(
        json.dumps(
            {
                "head_sha": code_sha,
                "base_sha": base_sha,
                "merge_base_sha": base_sha,
                "verdict": "PASS",
                "p0_count": 0,
                "p1_count": 0,
                "timestamp_utc": "2026-12-28T09:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    res_allow = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(repo))
    assert res_allow["decision"] == "allow", res_allow


def test_push_location_resolves_worktree_for_pr_create(tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    repo = tmp_path / "repo"
    head_sha = _init_repo(repo)
    _write_ops_config(repo, {"pr_verify_gate": {"require_create_receipt": True}})

    res = guard_universal_safety.evaluate_command(
        f'Push-Location "{repo}"; gh pr create --title "test"',
        cwd=str(other),
    )
    assert res["decision"] == "deny", res
    assert head_sha[:8] in res["reason"]


def test_bon_mav_false_allows_without_receipt(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write_ops_config(repo, {"bon_mav": {"require_create_receipt": False}})

    res = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(repo))
    assert res["decision"] == "allow", res


def test_pr_verify_gate_require_receipt_false_allows_without_receipt(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write_ops_config(repo, {"pr_verify_gate": {"require_receipt": False}})

    res = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(repo))
    assert res["decision"] == "allow", res


def test_optional_receipt_still_rejects_failed_corrupt_or_mismatched_head_receipt(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    head_sha = _init_repo(repo)
    _write_ops_config(repo, {"pr_verify_gate": {"require_create_receipt": False}})
    receipts_dir = repo / ".ops" / "pre_pr_receipts"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    head_receipt = receipts_dir / f"{head_sha}.json"
    wrong_sha = "0" * 40 if head_sha != "0" * 40 else "1" * 40

    # An unrelated stale SHA receipt does not block when receipts are optional.
    (receipts_dir / f"{wrong_sha}.json").write_text(
        json.dumps(
            {
                "head_sha": wrong_sha,
                "timestamp_utc": "2026-12-28T09:00:00Z",
                "all_passed": False,
            }
        ),
        encoding="utf-8",
    )
    assert guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(repo))["decision"] == "allow"

    for payload in (
        json.dumps(
            {
                "head_sha": head_sha,
                "timestamp_utc": "2026-12-28T09:00:00Z",
                "all_passed": False,
            }
        ),
        json.dumps(
            {
                "head_sha": wrong_sha,
                "timestamp_utc": "2026-12-28T09:00:00Z",
                "all_passed": True,
            }
        ),
        json.dumps(
            {
                "head_sha": head_sha,
                "timestamp_utc": "   ",
                "all_passed": True,
            }
        ),
        "{corrupt json",
    ):
        head_receipt.write_text(payload, encoding="utf-8")
        res = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(repo))
        assert res["decision"] == "deny", (payload, res)
        assert head_sha[:8] in res["reason"]


def test_require_create_receipt_false_keeps_astra_and_scar_checks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    _git(repo, "branch", "main", base_sha)
    _write_ops_config(
        repo,
        {
            "pr_verify_gate": {"require_create_receipt": False},
            "pre_pr": {
                "require_shift_left_astra": True,
                "require_shift_left_astra_strict": True,
            },
        },
    )

    feature_file = repo / "feature.py"
    feature_file.write_text("x = 1\n" * 30 + "subprocess.run(cmd)\n", encoding="utf-8")
    _git(repo, "add", "--", "feature.py")
    code_sha = _git(repo, "commit-tree", _git(repo, "write-tree"), "-p", "HEAD", "-m", "feat")
    _git(repo, "update-ref", "HEAD", code_sha)

    # Without .ops/pre_pr_receipts/<sha>.json, receipt gate is skipped but Astra gate still blocks.
    res_astra = guard_universal_safety.evaluate_command("gh pr create", cwd=str(repo))
    assert res_astra["decision"] == "deny", res_astra
    assert f"{code_sha}.astra.json" in res_astra["reason"]

    receipts_dir = repo / ".ops" / "pre_pr_receipts"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    (receipts_dir / f"{code_sha}.astra.json").write_text(
        json.dumps(
            {
                "head_sha": code_sha,
                "base_sha": base_sha,
                "merge_base_sha": base_sha,
                "verdict": "PASS",
                "p0_count": 0,
                "p1_count": 0,
                "timestamp_utc": "2026-12-28T09:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    scar_path = repo / ".ops" / "rsi" / "compiled_scar_rules.json"
    scar_path.parent.mkdir(parents=True, exist_ok=True)
    scar_path.write_text(
        json.dumps(
            {
                "rules": [
                    {
                        "rule_id": "TEST-01",
                        "language": "python",
                        "severity": "P1",
                        "active": True,
                        "affected_globs": ["**/*.py"],
                        "reason": "timeout required",
                        "kind": "ast_predicate",
                        "pattern_or_ast_predicate": "ast:call:subprocess.run:missing_kwarg:timeout",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    res_scar = guard_universal_safety.evaluate_command("gh pr create", cwd=str(repo))
    assert res_scar["decision"] == "deny", res_scar
    assert "TEST-01 in feature.py:31: timeout required" in res_scar["reason"]

    # Clearing the scar rule allows PR creation even with no .ops/pre_pr_receipts/<sha>.json.
    scar_path.unlink()
    res_ok = guard_universal_safety.evaluate_command("gh pr create", cwd=str(repo))
    assert res_ok["decision"] == "allow", res_ok


def test_linked_worktree_inherits_primary_require_create_receipt_false(tmp_path: Path) -> None:
    primary = tmp_path / "primary"
    _init_repo(primary)
    _write_ops_config(primary, {"pr_verify_gate": {"require_create_receipt": False}})
    worktree = tmp_path / "linked-wt"
    _git(primary, "worktree", "add", "-b", "wt-branch", str(worktree), "HEAD")

    res = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(worktree))
    assert res["decision"] == "allow", res

    # Verify standalone isolated Python (-I) invocation matches direct import behavior.
    payload = json.dumps(
        {
            "cwd": str(worktree),
            "toolCall": {"name": "run_command", "args": {"CommandLine": 'gh pr create --title "test"'}},
        }
    )
    proc = subprocess.run(
        [sys.executable, "-I", str(_GUARD_SCRIPT)],
        input=payload,
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    assert "deny" not in proc.stdout.lower(), proc.stdout


def test_linked_worktree_cannot_weaken_primary_require_create_receipt_true(tmp_path: Path) -> None:
    primary = tmp_path / "primary"
    _init_repo(primary)
    _write_ops_config(primary, {"pr_verify_gate": {"require_create_receipt": True}})
    worktree = tmp_path / "linked-wt"
    _git(primary, "worktree", "add", "-b", "wt-branch", str(worktree), "HEAD")
    _write_ops_config(worktree, {"pr_verify_gate": {"require_create_receipt": False}})

    res = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(worktree))
    assert res["decision"] == "deny", res


def test_linked_worktree_allows_when_primary_is_unconfigured(tmp_path: Path) -> None:
    primary = tmp_path / "primary"
    _init_repo(primary)
    worktree = tmp_path / "linked-wt"
    _git(primary, "worktree", "add", "-b", "wt-branch", str(worktree), "HEAD")
    _write_ops_config(worktree, {"pr_verify_gate": {"require_create_receipt": False}})

    res = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(worktree))
    assert res["decision"] == "allow", res


def test_primary_opt_out_cannot_weaken_strict_linked_worktree(tmp_path: Path) -> None:
    primary = tmp_path / "primary"
    _init_repo(primary)
    _write_ops_config(primary, {"pr_verify_gate": {"require_create_receipt": False}})
    worktree = tmp_path / "linked-wt"
    _git(primary, "worktree", "add", "-b", "wt-branch", str(worktree), "HEAD")
    (worktree / "fractalpus.config.json").write_text(
        json.dumps({"pr_verify_gate": {"require_create_receipt": True}}) + "\n",
        encoding="utf-8",
    )

    res = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(worktree))
    assert res["decision"] == "deny", res


def test_explicit_head_does_not_inherit_checkout_exemption(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    _git(repo, "branch", "main", base_sha)
    _write_ops_config(repo, {"pr_verify_gate": {"require_create_receipt": False}})

    # Branch B has a failed HEAD receipt while checkout remains on clean base A.
    _git(repo, "branch", "branch-b", base_sha)
    feature_file = repo / "feature.py"
    feature_file.write_text("x = 1\n" * 35, encoding="utf-8")
    _git(repo, "add", "--", "feature.py")
    b_sha = _git(repo, "commit-tree", _git(repo, "write-tree"), "-p", base_sha, "-m", "branch b")
    _git(repo, "update-ref", "refs/heads/branch-b", b_sha)
    _git(repo, "rm", "-f", "feature.py")

    receipts_dir = repo / ".ops" / "pre_pr_receipts"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    (receipts_dir / f"{b_sha}.json").write_text(
        json.dumps(
            {
                "head_sha": b_sha,
                "timestamp_utc": "2026-12-28T09:00:00Z",
                "all_passed": False,
            }
        ),
        encoding="utf-8",
    )

    for cmd in (
        'gh pr create --head branch-b --title "test"',
        'gh pr create -H branch-b --title "test"',
    ):
        res = guard_universal_safety.evaluate_command(cmd, cwd=str(repo))
        assert res["decision"] == "deny", (cmd, res)
        assert b_sha[:8] in res["reason"]


def test_explicit_repo_override_does_not_inherit_exemption(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write_ops_config(
        repo,
        {
            "github": {"repo": "org/allowed-repo"},
            "pr_verify_gate": {"require_create_receipt": False},
        },
    )

    # Matching repo keeps the opt-out.
    res_match = guard_universal_safety.evaluate_command(
        'gh pr create --repo org/allowed-repo --title "test"', cwd=str(repo)
    )
    assert res_match["decision"] == "allow", res_match

    # Mismatched --repo, -R, and GH_REPO overrides lose the opt-out.
    for cmd in (
        'gh pr create --repo org/other-repo --title "test"',
        'gh pr create -R org/other-repo --title "test"',
        'GH_REPO=org/other-repo gh pr create --title "test"',
    ):
        res = guard_universal_safety.evaluate_command(cmd, cwd=str(repo))
        assert res["decision"] == "deny", (cmd, res)


def test_unresolved_cd_target_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write_ops_config(repo, {"pr_verify_gate": {"require_create_receipt": False}})

    res = guard_universal_safety.evaluate_command('cd "$env:TARGET"; gh pr create --title "test"', cwd=str(repo))
    assert res["decision"] == "deny", res
    assert "directory change target" in res["reason"]


def test_inaccessible_receipt_is_not_treated_as_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    head_sha = _init_repo(repo)
    _write_ops_config(repo, {"pr_verify_gate": {"require_create_receipt": False}})
    real_lstat = os.lstat

    def _deny_receipt_lstat(path: os.PathLike[str] | str) -> os.stat_result:
        if f"{head_sha}.json" in str(path):
            raise PermissionError("access denied")
        return real_lstat(path)

    monkeypatch.setattr(os, "lstat", _deny_receipt_lstat)
    res = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(repo))
    assert res["decision"] == "deny", res
    assert head_sha[:8] in res["reason"]


def test_nested_ops_config_cannot_weaken_repo_root_requirement(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write_ops_config(repo, {"pr_verify_gate": {"require_create_receipt": True}})
    nested = repo / "tests"
    nested.mkdir()
    _write_ops_config(nested, {"pr_verify_gate": {"require_create_receipt": False}})

    res_direct = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(nested))
    assert res_direct["decision"] == "deny", res_direct

    res_cd = guard_universal_safety.evaluate_command('cd tests && gh pr create --title "test"', cwd=str(repo))
    assert res_cd["decision"] == "deny", res_cd


def test_cd_into_repo_with_malformed_config_fails_closed(tmp_path: Path) -> None:
    caller = tmp_path / "repo_a"
    _init_repo(caller)
    _write_ops_config(caller, {"pr_verify_gate": {"require_create_receipt": False}})

    target = tmp_path / "repo_b"
    _init_repo(target)
    bad_cfg = target / ".ops" / "fractalpus.json"
    bad_cfg.parent.mkdir(parents=True, exist_ok=True)
    bad_cfg.write_text("{malformed json", encoding="utf-8")

    res_direct = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(target))
    assert res_direct["decision"] == "deny", res_direct

    res_cd = guard_universal_safety.evaluate_command(
        f'cd "{target}" && gh pr create --title "test"',
        cwd=str(caller),
    )
    assert res_cd["decision"] == "deny", res_cd


def test_self_test_isolated_from_user_config_opt_out(tmp_path: Path) -> None:
    user_cfg = tmp_path / "user-config.json"
    user_cfg.write_text(
        json.dumps({"pr_verify_gate": {"require_create_receipt": False}}),
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["FRACTALPUS_USER_CONFIG"] = str(user_cfg)
    proc = subprocess.run(
        [sys.executable, "-I", str(_GUARD_SCRIPT), "--self-test"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_cd_into_repo_with_require_create_receipt_false(tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write_ops_config(repo, {"pr_verify_gate": {"require_create_receipt": False}})

    res = guard_universal_safety.evaluate_command(
        f'cd "{repo}" && gh pr create --title "test"',
        cwd=str(other),
    )
    assert res["decision"] == "allow", res


def _setup_moving_main_repo(tmp_path: Path, *, main_file: str) -> tuple[Path, str, str, str]:
    """Create a repo with origin/main advancing after feature branched off.

    Returns (repo, merge_base_sha, new_origin_main_sha, feature_head_sha).
    """
    repo = tmp_path / "repo"
    merge_base_sha = _init_repo(repo)
    _git(repo, "branch", "main", merge_base_sha)
    _git(repo, "update-ref", "refs/remotes/origin/main", merge_base_sha)
    _write_ops_config(
        repo,
        {
            "pr_verify_gate": {"require_create_receipt": False},
            "pre_pr": {
                "require_shift_left_astra": True,
                "require_shift_left_astra_strict": True,
            },
        },
    )

    # Feature branch modifies feature.py (>30 LOC to trigger Shift-Left Astra gate).
    feature_file = repo / "feature.py"
    feature_file.write_text("x = 1\n" * 40, encoding="utf-8")
    _git(repo, "add", "--", "feature.py")
    feature_sha = _git(repo, "commit-tree", _git(repo, "write-tree"), "-p", merge_base_sha, "-m", "feat")
    _git(repo, "update-ref", "HEAD", feature_sha)

    # Advance origin/main with a separate commit touching `main_file`.
    _git(repo, "read-tree", merge_base_sha)
    main_target = repo / main_file
    main_target.write_text("y = 2\n" * 5, encoding="utf-8")
    _git(repo, "add", "--", main_file)
    new_main_sha = _git(repo, "commit-tree", _git(repo, "write-tree"), "-p", merge_base_sha, "-m", "main advance")
    _git(repo, "update-ref", "refs/remotes/origin/main", new_main_sha)
    # Restore working tree/index to feature HEAD.
    _git(repo, "checkout", "-f", "HEAD")
    return repo, merge_base_sha, new_main_sha, feature_sha


def _write_astra_receipt(
    repo: Path,
    *,
    head_sha: str,
    base_sha: str,
    merge_base_sha: str,
    base_ref: str = "origin/main",
) -> None:
    receipts_dir = repo / ".ops" / "pre_pr_receipts"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    (receipts_dir / f"{head_sha}.astra.json").write_text(
        json.dumps(
            {
                "head_sha": head_sha,
                "base_sha": base_sha,
                "merge_base_sha": merge_base_sha,
                "base_ref": base_ref,
                "verdict": "PASS",
                "p0_count": 0,
                "p1_count": 0,
                "timestamp_utc": "2026-12-28T09:00:00Z",
            }
        ),
        encoding="utf-8",
    )


def test_explicit_base_main_allows_disjoint_moving_origin_main(tmp_path: Path) -> None:
    repo, merge_base_sha, _new_main_sha, feature_sha = _setup_moving_main_repo(
        tmp_path, main_file="unrelated.py"
    )
    # Receipt was cut against merge_base_sha before origin/main advanced on unrelated.py.
    _write_astra_receipt(
        repo, head_sha=feature_sha, base_sha=merge_base_sha, merge_base_sha=merge_base_sha
    )

    res = guard_universal_safety.evaluate_command(
        'gh pr create --base main --title "disjoint moving main"', cwd=str(repo)
    )
    assert res["decision"] == "allow", res


def test_explicit_base_main_denies_overlapping_moving_origin_main(tmp_path: Path) -> None:
    repo, merge_base_sha, _new_main_sha, feature_sha = _setup_moving_main_repo(
        tmp_path, main_file="feature.py"
    )
    # origin/main modified feature.py, which overlaps the PR diff -> must DENY.
    _write_astra_receipt(
        repo, head_sha=feature_sha, base_sha=merge_base_sha, merge_base_sha=merge_base_sha
    )

    res = guard_universal_safety.evaluate_command(
        'gh pr create --base main --title "overlapping moving main"', cwd=str(repo)
    )
    assert res["decision"] == "deny", res
    assert "mismatched base_sha" in res["reason"]


def test_explicit_base_main_denies_mismatched_merge_base_sha(tmp_path: Path) -> None:
    repo, merge_base_sha, new_main_sha, feature_sha = _setup_moving_main_repo(
        tmp_path, main_file="unrelated.py"
    )
    wrong_mb = "0" * 40 if merge_base_sha != "0" * 40 else "1" * 40
    _write_astra_receipt(
        repo, head_sha=feature_sha, base_sha=new_main_sha, merge_base_sha=wrong_mb
    )

    res = guard_universal_safety.evaluate_command(
        'gh pr create --base main --title "wrong merge base"', cwd=str(repo)
    )
    assert res["decision"] == "deny", res
    assert "mismatched merge_base_sha" in res["reason"]


def test_explicit_base_main_fails_closed_when_git_diff_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, merge_base_sha, _new_main_sha, feature_sha = _setup_moving_main_repo(
        tmp_path, main_file="unrelated.py"
    )
    _write_astra_receipt(
        repo, head_sha=feature_sha, base_sha=merge_base_sha, merge_base_sha=merge_base_sha
    )
    real_run = guard_universal_safety.subprocess.run

    def _fail_base_diff(cmd, *args, **kwargs):
        if isinstance(cmd, list) and "diff" in cmd and "--name-only" in cmd:
            raise OSError("simulated git failure")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(guard_universal_safety.subprocess, "run", _fail_base_diff)
    res = guard_universal_safety.evaluate_command(
        'gh pr create --base main --title "diff failure"', cwd=str(repo)
    )
    assert res["decision"] == "deny", res
    assert "mismatched base_sha" in res["reason"]


def test_astra_dispatcher_audit_refs_returns_origin_main_head_not_merge_base(
    tmp_path: Path,
) -> None:
    from fractalpus.astra_pool.dispatcher import _audit_refs

    repo, merge_base_sha, new_main_sha, feature_sha = _setup_moving_main_repo(
        tmp_path, main_file="unrelated.py"
    )
    assert new_main_sha != merge_base_sha
    head, base_sha = _audit_refs(repo, "origin/main")
    assert head == feature_sha
    assert base_sha == new_main_sha
    assert base_sha != merge_base_sha


def test_explicit_base_main_denies_forged_base_sha_outside_base_history(
    tmp_path: Path,
) -> None:
    repo, merge_base_sha, _new_main_sha, feature_sha = _setup_moving_main_repo(
        tmp_path, main_file="unrelated.py"
    )
    # Receipt claims base_sha=feature_sha (not in merge_base..origin/main) despite disjoint advance.
    _write_astra_receipt(
        repo, head_sha=feature_sha, base_sha=feature_sha, merge_base_sha=merge_base_sha
    )
    res = guard_universal_safety.evaluate_command(
        'gh pr create --base main --title "forged base sha"', cwd=str(repo)
    )
    assert res["decision"] == "deny", res
    assert "mismatched base_sha" in res["reason"]
