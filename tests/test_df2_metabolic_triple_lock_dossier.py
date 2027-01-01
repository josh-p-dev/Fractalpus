"""Behavioral tests for DF2 metabolic sandbox solver, triple-lock gate, and R7 dossier."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.metabolic.r7_submission_dossier import (
    BucketAAirlockBlockedError,
    build_dossier,
)
from fractalpus.metabolic.sandbox_solver import SandboxReceipt, run_in_sandbox
from fractalpus.metabolic.triple_lock_gate import (
    TierBConsentToken,
    evaluate_triple_lock,
    scan_bucket_a_airlock,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _passing_receipt(patch_diff: str = "") -> SandboxReceipt:
    return SandboxReceipt(
        passed=True,
        exit_code=0,
        command=[sys.executable, "-c", "print('ok')"],
        stdout="ok\n",
        stderr="",
        patch_diff=patch_diff,
        worktree_path="/sandbox/repo",
        network_disabled=True,
    )


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    (repo_dir / "sample.txt").write_text("initial\n", encoding="utf-8")
    subprocess.run(["git", "add", "sample.txt"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )


def test_triple_lock_missing_lock_1_fails_closed() -> None:
    failing_receipt = SandboxReceipt(
        passed=False,
        exit_code=1,
        command=[sys.executable, "-c", "raise SystemExit(1)"],
        stdout="",
        stderr="boom\n",
        patch_diff="",
        worktree_path="/sandbox/repo",
        network_disabled=True,
    )
    verdict = evaluate_triple_lock(
        receipt=failing_receipt,
        content="diff --git a/a.py b/a.py\n+x = 1\n",
        consent=TierBConsentToken(token="approved-ticket-123", approver="human-op"),
    )
    assert verdict.status == "blocked"
    assert verdict.ready_for_human_submit is False
    assert "offline_tests_green" in verdict.missing_locks


def test_triple_lock_missing_lock_2_fails_closed() -> None:
    synthetic_key = "sk-" + "live_" + "0123456789abcdef0123456789abcdef"
    verdict = evaluate_triple_lock(
        receipt=_passing_receipt(),
        content=f"token = '{synthetic_key}'\n",
        consent="approved-ticket-123",
    )
    assert verdict.status == "blocked"
    assert verdict.ready_for_human_submit is False
    assert "bucket_a_airlock_clean" in verdict.missing_locks
    assert synthetic_key not in " ".join(verdict.airlock_findings)


def test_triple_lock_missing_lock_3_fails_closed() -> None:
    verdict = evaluate_triple_lock(
        receipt=_passing_receipt(),
        content="clean diff\n",
        consent=None,
    )
    assert verdict.status == "blocked"
    assert verdict.ready_for_human_submit is False
    assert "tier_b_human_consent" in verdict.missing_locks


@pytest.mark.parametrize(
    "bad_token",
    ["", "   ", "todo", "PLACEHOLDER", "none", "null", "tbd", "changeme", "example", "xxx"],
)
def test_triple_lock_rejects_empty_and_placeholder_consent(bad_token: str) -> None:
    verdict = evaluate_triple_lock(
        receipt=_passing_receipt(),
        content="clean diff\n",
        consent=TierBConsentToken(token=bad_token),
    )
    assert verdict.status == "blocked"
    assert verdict.ready_for_human_submit is False
    assert verdict.locks["tier_b_human_consent"] is False
    assert "tier_b_human_consent" in verdict.missing_locks


def test_triple_lock_all_three_locks_pass() -> None:
    verdict = evaluate_triple_lock(
        receipt=_passing_receipt(),
        content="diff --git a/a.py b/a.py\n+print('clean')\n",
        consent=TierBConsentToken(token="approved-ticket-456", approver="human-op"),
    )
    assert verdict.status == "ready_for_human_submit"
    assert verdict.ready_for_human_submit is True
    assert verdict.missing_locks == []
    assert verdict.airlock_findings == []


def test_adversarial_lock_2_api_key_blocks_dossier_without_writing(tmp_path: Path) -> None:
    synthetic_key = "sk-" + "live_" + "0123456789abcdef0123456789abcdef"
    patch = f"diff --git a/cfg.py b/cfg.py\n+API_KEY = '{synthetic_key}'\n"
    out_dir = tmp_path / "dossier_out"

    with pytest.raises(BucketAAirlockBlockedError) as exc_info:
        build_dossier(
            receipt=_passing_receipt(patch_diff=patch),
            patch_diff=patch,
            consent="approved-ticket-789",
            output_dir=out_dir,
        )

    assert exc_info.value.findings
    assert synthetic_key not in " ".join(exc_info.value.findings)
    assert not out_dir.exists() or list(out_dir.iterdir()) == []

    verdict = evaluate_triple_lock(
        receipt=_passing_receipt(patch_diff=patch),
        content=patch,
        consent="approved-ticket-789",
    )
    assert synthetic_key not in " ".join(verdict.airlock_findings)
    assert synthetic_key not in " ".join(scan_bucket_a_airlock(patch))


def test_adversarial_lock_2_local_host_paths_block_dossier(tmp_path: Path) -> None:
    win_path = "C:" + "\\Users\\" + "alice\\secret.txt"
    posix_path = "/home/" + "alice/project/file.py"

    for label, leaked_path in (("win", win_path), ("posix", posix_path)):
        out_dir = tmp_path / f"dossier_{label}"
        patch = f"diff --git a/p.py b/p.py\n+PATH = '{leaked_path}'\n"
        with pytest.raises(BucketAAirlockBlockedError) as exc_info:
            build_dossier(
                receipt=_passing_receipt(patch_diff=patch),
                patch_diff=patch,
                consent="approved-ticket-999",
                output_dir=out_dir,
            )
        assert exc_info.value.findings
        assert leaked_path not in " ".join(exc_info.value.findings)
        assert not out_dir.exists() or list(out_dir.iterdir()) == []


def test_offline_sandbox_runs_command_and_leaves_source_unmutated(tmp_path: Path) -> None:
    source_repo = tmp_path / "source_repo"
    _init_git_repo(source_repo)

    receipt = run_in_sandbox(
        source_repo,
        [
            sys.executable,
            "-c",
            (
                "from pathlib import Path; "
                "p = Path('sample.txt'); "
                "p.write_text('modified\\n', encoding='utf-8'); "
                "print('sandbox-ok')"
            ),
        ],
    )

    assert receipt.passed is True
    assert receipt.exit_code == 0
    assert "sandbox-ok" in receipt.stdout
    assert receipt.stderr == ""
    assert "-initial" in receipt.patch_diff
    assert "+modified" in receipt.patch_diff
    assert receipt.network_disabled is True
    assert (source_repo / "sample.txt").read_text(encoding="utf-8") == "initial\n"


def test_dossier_generation_ready_and_blocked_statuses(tmp_path: Path) -> None:
    clean_patch = "diff --git a/sample.txt b/sample.txt\n-initial\n+updated\n"
    ready_dir = tmp_path / "ready"
    ready_dossier = build_dossier(
        receipt=_passing_receipt(patch_diff=clean_patch),
        patch_diff=clean_patch,
        consent=TierBConsentToken(token="approved-release-1", approver="human-op"),
        output_dir=ready_dir,
    )

    assert ready_dossier.verdict.status == "ready_for_human_submit"
    assert ready_dossier.markdown_path is not None
    assert ready_dossier.json_path is not None
    ready_md = Path(ready_dossier.markdown_path).read_text(encoding="utf-8")
    ready_json = json.loads(Path(ready_dossier.json_path).read_text(encoding="utf-8"))
    assert "ready_for_human_submit" in ready_md
    assert ready_json["verdict"]["status"] == "ready_for_human_submit"

    blocked_dir = tmp_path / "blocked_no_consent"
    blocked_dossier = build_dossier(
        receipt=_passing_receipt(patch_diff=clean_patch),
        patch_diff=clean_patch,
        consent=None,
        output_dir=blocked_dir,
    )
    assert blocked_dossier.verdict.status == "blocked"
    assert blocked_dossier.markdown_path is not None
    assert blocked_dossier.json_path is not None
    blocked_md = Path(blocked_dossier.markdown_path).read_text(encoding="utf-8")
    blocked_json = json.loads(Path(blocked_dossier.json_path).read_text(encoding="utf-8"))
    assert "blocked" in blocked_md
    assert "ready_for_human_submit" not in blocked_md
    assert blocked_json["verdict"]["status"] == "blocked"
    assert blocked_json["verdict"]["ready_for_human_submit"] is False

    blocked_lock1_dir = tmp_path / "blocked_lock1"
    blocked_lock1 = build_dossier(
        receipt=None,
        patch_diff=clean_patch,
        consent="approved-release-2",
        output_dir=blocked_lock1_dir,
    )
    assert blocked_lock1.verdict.status == "blocked"
    assert blocked_lock1.markdown_path is not None
    assert "ready_for_human_submit" not in Path(blocked_lock1.markdown_path).read_text(
        encoding="utf-8"
    )


def test_zero_auto_submit_subprocess_calls() -> None:
    targets = [
        REPO_ROOT / "fractalpus" / "metabolic" / "sandbox_solver.py",
        REPO_ROOT / "fractalpus" / "metabolic" / "triple_lock_gate.py",
        REPO_ROOT / "fractalpus" / "metabolic" / "r7_submission_dossier.py",
    ]
    forbidden_fragments = ("git push", "gh pr create")

    for target in targets:
        source = target.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(target))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            call_src = ast.unparse(node)
            if "subprocess" not in call_src:
                continue
            normalized = " ".join(
                str(const.value)
                for const in ast.walk(node)
                if isinstance(const, ast.Constant) and isinstance(const.value, str)
            ).lower()
            for fragment in forbidden_fragments:
                assert fragment not in normalized, (
                    f"Forbidden auto-submit command '{fragment}' found in {target}"
                )
