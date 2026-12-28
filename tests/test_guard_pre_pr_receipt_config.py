"""Behavioral regression tests for `pr_verify_gate.require_create_receipt` in guard_universal_safety."""
from __future__ import annotations

import json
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
        None,
        {"pr_verify_gate": {"require_create_receipt": True}},
        {"pr_verify_gate": {"require_create_receipt": "false"}},
        {"bon_mav": {"require_create_receipt": True}},
        {
            "pr_verify_gate": {"require_create_receipt": False},
            "bon_mav": {"require_create_receipt": True},
        },
    ],
)
def test_require_create_receipt_true_unset_or_nonbool_blocks_without_receipt(
    tmp_path: Path, config_payload: dict | None
) -> None:
    repo = tmp_path / "repo"
    head_sha = _init_repo(repo)
    if config_payload is not None:
        _write_ops_config(repo, config_payload)

    res = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(repo))
    assert res["decision"] == "deny", res
    assert head_sha[:8] in res["reason"]
    assert "pre-pr-verify" in res["reason"]


def test_bon_mav_false_allows_without_receipt(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write_ops_config(repo, {"bon_mav": {"require_create_receipt": False}})

    res = guard_universal_safety.evaluate_command('gh pr create --title "test"', cwd=str(repo))
    assert res["decision"] == "allow", res


def test_require_create_receipt_false_keeps_astra_and_scar_checks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    _git(repo, "branch", "main", base_sha)
    _write_ops_config(repo, {"pr_verify_gate": {"require_create_receipt": False}})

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
