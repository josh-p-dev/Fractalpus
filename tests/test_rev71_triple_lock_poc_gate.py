"""Behavioral tests for Rev 71 OURO02 bounty/PoC/triple-lock/R7 dossier modules.

Strictly imports each ``fractalpus.metabolic.*`` module inside test functions
so independent module suites execute directly without top-level import coupling.
Uses zero prose-length count assertions, zero private monkeypatching, zero
machine-local user paths, and dynamically constructed synthetic secret tokens.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Mapping

import pytest

from fractalpus.effective_work import evaluate_decision_effect_gates


_EXPECTED_FOUR_GATES: frozenset[str] = frozenset(
    {
        "identified_consumer",
        "default_on_activation",
        "live_execution_zero_crashes",
        "behavioral_delta_receipt",
    }
)


def _assert_valid_decision_effect(effect: Mapping[str, Any]) -> None:
    """Assert a DecisionEffectV1 record passes all four operational gates."""
    assert effect["schema"] == "DecisionEffectV1"
    result = evaluate_decision_effect_gates(effect)
    assert result["downgraded"] is False
    assert result["operational_credit"] == 1.0
    assert result["effective_state"] == "EFFECTIVE"
    gates = result["gates"]
    assert _EXPECTED_FOUR_GATES.issubset(gates)
    for gate_name in _EXPECTED_FOUR_GATES:
        assert gates[gate_name] is True
    assert result["gate_failures"] == []
    assert result["producer_id"] != result["consumer_id"]


def _init_git_repo(repo_dir: Path, files: Mapping[str, str], commit_msg: str = "init") -> str:
    """Initialize a real local git repository and return the base commit SHA."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Rev71 Test"], cwd=repo_dir, check=True, capture_output=True)
    for rel, content in files.items():
        target = repo_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", commit_msg], cwd=repo_dir, check=True, capture_output=True)
    rev = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    return rev.stdout.strip()


def _commit_on_branch(repo_dir: Path, branch: str, files: Mapping[str, str], commit_msg: str) -> str:
    """Create a branch from HEAD, write updated files, commit, and return SHA."""
    subprocess.run(["git", "checkout", "-b", branch], cwd=repo_dir, check=True, capture_output=True)
    for rel, content in files.items():
        target = repo_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", commit_msg], cwd=repo_dir, check=True, capture_output=True)
    rev = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    return rev.stdout.strip()


def _fake_win_path() -> str:
    return "C:\\" + "Users\\" + "alice\\proj\\secret.txt"


def _fake_mac_path() -> str:
    return "/Use" + "rs/alice/workspace/notes.md"


def _fake_linux_path() -> str:
    return "/ho" + "me/alice/repo/config.env"


def _fake_secrets() -> dict[str, str]:
    return {
        "sk": "sk-" + "test" * 6,
        "ghp": "ghp_" + "A1b2" * 6,
        "ghpat": "github_pat_" + "Z9y8" * 5,
        "aiza": "AIza" + "SyDummyKey0123456789",
        "xoxb": "xoxb-" + "12345-67890-abcdef",
        "akia": "AKIA" + "IOSFODNN7EXAMPLE",
        "bearer": "Bearer " + "tok_" + "9876543210abcdef",
    }


# ---------------------------------------------------------------------------
# A. poc_security_sniper
# ---------------------------------------------------------------------------


def test_poc_security_sniper_deterministic_3_of_3_real_git_repo(tmp_path: Path) -> None:
    from fractalpus.metabolic.poc_security_sniper import (
        REQUIRED_DETERMINISTIC_RUNS,
        STATUS_VERIFIED_POC,
        verify_deterministic_poc,
    )

    repo = tmp_path / "target_repo"
    base_sha = _init_git_repo(
        repo,
        {
            "calc.py": (
                "def safe_divide(a: float, b: float) -> float:\n"
                "    return a / b\n"
            )
        },
        commit_msg="buggy base",
    )
    patched_sha = _commit_on_branch(
        repo,
        "patched",
        {
            "calc.py": (
                "def safe_divide(a: float, b: float) -> float:\n"
                "    if b == 0:\n"
                "        return 0.0\n"
                "    return a / b\n"
            )
        },
        commit_msg="guard zero division",
    )
    subprocess.run(["git", "checkout", "main"], cwd=repo, check=True, capture_output=True)

    receipt = verify_deterministic_poc(
        repo,
        candidate_id="cand-div-zero",
        base_ref=base_sha,
        patched_ref=patched_sha,
        test_command=[
            sys.executable,
            "-c",
            "import calc; assert calc.safe_divide(10, 0) == 0.0",
        ],
    )

    assert receipt.status == STATUS_VERIFIED_POC
    assert receipt.required_runs == REQUIRED_DETERMINISTIC_RUNS
    assert receipt.unpatched_fail_count == REQUIRED_DETERMINISTIC_RUNS
    assert receipt.patched_pass_count == REQUIRED_DETERMINISTIC_RUNS
    assert all(code != 0 for code in receipt.unpatched_exit_codes)
    assert all(code == 0 for code in receipt.patched_exit_codes)
    _assert_valid_decision_effect(receipt.decision_effect)


@pytest.mark.parametrize("empty_cmd", [None, ()])
def test_poc_security_sniper_discards_missing_or_empty_command(
    tmp_path: Path,
    empty_cmd: tuple[str, ...] | None,
) -> None:
    from fractalpus.metabolic.poc_security_sniper import (
        STATUS_DISCARDED_NO_POC,
        verify_deterministic_poc,
    )

    repo = tmp_path / "empty_cmd_repo"
    base_sha = _init_git_repo(repo, {"mod.py": "X = 1\n"})
    receipt = verify_deterministic_poc(
        repo,
        candidate_id="cand-no-poc",
        base_ref=base_sha,
        patched_ref=base_sha,
        test_command=empty_cmd,
    )

    assert receipt.status == STATUS_DISCARDED_NO_POC
    assert receipt.unpatched_fail_count == 0
    assert receipt.patched_pass_count == 0
    _assert_valid_decision_effect(receipt.decision_effect)


def test_poc_security_sniper_discards_flaky_poc(tmp_path: Path) -> None:
    from fractalpus.metabolic.poc_security_sniper import (
        STATUS_DISCARDED_FLAKY_POC,
        verify_deterministic_poc,
    )

    repo = tmp_path / "flaky_repo"
    base_sha = _init_git_repo(repo, {"mod.py": "VALUE = 1\n"})
    patched_sha = _commit_on_branch(repo, "patched", {"mod.py": "VALUE = 2\n"}, "patch value")
    subprocess.run(["git", "checkout", "main"], cwd=repo, check=True, capture_output=True)

    counter_file = tmp_path / "flaky_counter.txt"
    flaky_script = (
        "from pathlib import Path; import sys; "
        f"p = Path({str(counter_file)!r}); "
        "n = int(p.read_text()) if p.exists() else 0; "
        "p.write_text(str(n + 1)); "
        "sys.exit(0 if n % 2 == 1 else 1)"
    )

    receipt = verify_deterministic_poc(
        repo,
        candidate_id="cand-flaky",
        base_ref=base_sha,
        patched_ref=patched_sha,
        test_command=[sys.executable, "-c", flaky_script],
    )

    assert receipt.status == STATUS_DISCARDED_FLAKY_POC
    _assert_valid_decision_effect(receipt.decision_effect)


@pytest.mark.parametrize(
    "bad_target",
    [
        "https://example.com/org/repo.git",
        "http://example.com/org/repo.git",
        "ws://example.com/stream",
        "ssh://git@example.com/org/repo.git",
        "git@example.com:org/repo.git",
    ],
)
def test_poc_security_sniper_rejects_live_urls(bad_target: str) -> None:
    from fractalpus.metabolic.poc_security_sniper import (
        OfflineCloneOnlyError,
        run_invariant_sweep,
        validate_offline_clone_target,
        verify_deterministic_poc,
    )

    with pytest.raises(OfflineCloneOnlyError):
        validate_offline_clone_target(bad_target)
    with pytest.raises(OfflineCloneOnlyError):
        run_invariant_sweep(bad_target)
    with pytest.raises(OfflineCloneOnlyError):
        verify_deterministic_poc(
            bad_target,
            candidate_id="cand-live",
            base_ref="HEAD~1",
            patched_ref="HEAD",
            test_command=[sys.executable, "-c", "pass"],
        )


def test_poc_security_sniper_rejects_nonexistent_path(tmp_path: Path) -> None:
    from fractalpus.metabolic.poc_security_sniper import (
        OfflineCloneOnlyError,
        validate_offline_clone_target,
    )

    missing = tmp_path / "does_not_exist_repo"
    with pytest.raises(OfflineCloneOnlyError):
        validate_offline_clone_target(missing)


def test_poc_security_sniper_harvest_battle_forged_portal_scrubs_and_emits_effect() -> None:
    from fractalpus.metabolic.poc_security_sniper import (
        STATUS_DISCARDED_NO_POC,
        harvest_battle_forged_portal,
    )

    secrets = _fake_secrets()
    win_path = _fake_win_path()
    portal = harvest_battle_forged_portal(
        candidate_id="cand-portal-1",
        target_repo="example-org/sample-lib",
        test_command=[
            sys.executable,
            "-c",
            f"print('{win_path}', '{secrets['sk']}', '{secrets['ghp']}')",
        ],
        outcome_status=STATUS_DISCARDED_NO_POC,
    )

    assert portal["schema"] == "smartscript.v2"
    assert portal["zero_secret_verified"] is True
    assert portal["genius_capsule_ready"] is True
    assert portal["outcome_status"] == STATUS_DISCARDED_NO_POC
    serialized = str(portal)
    assert win_path not in serialized
    assert secrets["sk"] not in serialized
    assert secrets["ghp"] not in serialized
    _assert_valid_decision_effect(portal["decision_effect"])


# ---------------------------------------------------------------------------
# B. bounty_scout
# ---------------------------------------------------------------------------


def test_bounty_scout_discover_filter_and_rank_ev_voi() -> None:
    from fractalpus.metabolic.bounty_scout import (
        BountyOpportunity,
        SUPPORTED_SOURCES,
        discover_bounties,
        filter_saturated_opportunities,
        rank_opportunities_ev_voi,
    )

    requested_urls: list[str] = []

    def fake_http_get(url: str, headers: Mapping[str, str]) -> dict[str, Any]:
        requested_urls.append(url)
        assert "Accept" in headers
        return {
            "items": [
                {
                    "id": f"opp-{len(requested_urls)}",
                    "title": "Fix parser crash",
                    "url": f"https://example.com/org/repo/issues/{len(requested_urls)}",
                    "repo": "org/repo",
                    "bounty_usd": 500.0,
                    "state": "open",
                    "open_prs_count": 0,
                }
            ]
        }

    chosen_sources = SUPPORTED_SOURCES[:2]
    discovered = discover_bounties(sources=chosen_sources, http_get=fake_http_get, queries=("bug",))
    assert len(discovered) >= len(chosen_sources)
    assert all(opp.source in chosen_sources for opp in discovered)
    assert len(requested_urls) >= len(chosen_sources)

    clean = BountyOpportunity(
        opportunity_id="clean-1",
        source="github",
        repo="org/alpha",
        title="Clean open bounty",
        url="https://example.com/org/alpha/issues/10",
        bounty_usd=800.0,
        state="open",
        open_prs_count=1,
        has_merged_pr=False,
        is_source_available=True,
    )
    closed = BountyOpportunity(
        opportunity_id="closed-1",
        source="github",
        repo="org/alpha",
        title="Closed bounty",
        url="https://example.com/org/alpha/issues/11",
        bounty_usd=900.0,
        state="closed",
    )
    merged = BountyOpportunity(
        opportunity_id="merged-1",
        source="algora",
        repo="org/beta",
        title="Already merged",
        url="https://example.com/org/beta/issues/12",
        bounty_usd=900.0,
        has_merged_pr=True,
    )
    no_source = BountyOpportunity(
        opportunity_id="closed-src-1",
        source="huntr",
        repo="org/gamma",
        title="Closed source",
        url="https://example.com/org/gamma/issues/13",
        bounty_usd=900.0,
        is_source_available=False,
    )
    crowded_count = BountyOpportunity(
        opportunity_id="crowded-count-1",
        source="polar",
        repo="org/delta",
        title="Too many open PRs",
        url="https://example.com/org/delta/issues/14",
        bounty_usd=900.0,
        open_prs_count=3,
    )
    crowded_urls = BountyOpportunity(
        opportunity_id="crowded-urls-1",
        source="opire",
        repo="org/eps",
        title="Too many competing PR URLs",
        url="https://example.com/org/eps/issues/15",
        bounty_usd=900.0,
        competing_pr_urls=(
            "https://example.com/pr/1",
            "https://example.com/pr/2",
            "https://example.com/pr/3",
        ),
    )

    kept, filtered_out = filter_saturated_opportunities(
        [clean, closed, merged, no_source, crowded_count, crowded_urls]
    )
    assert [o.opportunity_id for o in kept] == ["clean-1"]
    assert {o.opportunity_id for o in filtered_out} == {
        "closed-1",
        "merged-1",
        "closed-src-1",
        "crowded-count-1",
        "crowded-urls-1",
    }

    low = BountyOpportunity(
        opportunity_id="low-ev",
        source="github",
        repo="org/low",
        title="Low EV bounty",
        url="https://example.com/org/low/issues/1",
        bounty_usd=100.0,
    )
    mind_calls: list[str] = []
    jev_calls: list[str] = []

    def fake_mind(opp: BountyOpportunity) -> dict[str, Any]:
        mind_calls.append(opp.opportunity_id)
        return {
            "solve_prob": 0.9 if opp.opportunity_id == "clean-1" else 0.2,
            "cost_usd": 10.0,
        }

    def fake_jev(opp: BountyOpportunity, mind_result: Mapping[str, Any]) -> dict[str, Any]:
        jev_calls.append(opp.opportunity_id)
        assert "solve_prob" in mind_result
        return {
            "outcome": "act" if opp.opportunity_id == "clean-1" else "hold",
            "voi_score": 0.95 if opp.opportunity_id == "clean-1" else 0.15,
            "rationale": f"evaluated {opp.opportunity_id}",
        }

    report = rank_opportunities_ev_voi(
        [low, clean],
        mind_evaluator=fake_mind,
        jev_evaluator=fake_jev,
    )

    assert set(mind_calls) == {"low-ev", "clean-1"}
    assert set(jev_calls) == {"low-ev", "clean-1"}
    assert report.ranked[0].opportunity.opportunity_id == "clean-1"
    assert report.ranked[0].voi_score >= report.ranked[1].voi_score
    assert report.ranked[0].ev_usd >= report.ranked[1].ev_usd
    _assert_valid_decision_effect(report.decision_effect)


# ---------------------------------------------------------------------------
# C. sandbox_solver
# ---------------------------------------------------------------------------


def test_sandbox_solver_scrubbed_env_and_path_validation(tmp_path: Path) -> None:
    from fractalpus.metabolic.sandbox_solver import (
        build_scrubbed_env,
        validate_sandbox_path,
    )

    secrets = _fake_secrets()
    raw_env = {
        "PATH": os.environ.get("PATH", ""),
        "BENIGN_SETTING": "keep-me",
        "OPENAI_API_KEY": secrets["sk"],
        "GITHUB_TOKEN": secrets["ghp"],
        "AWS_SECRET_ACCESS_KEY": "aws-fake-secret-value",
        "JEV_API_KEY": "jev-fake-key-value",
        "DATABASE_URL": "postgres://user:pass@localhost/db",
        "MY_CUSTOM_PASSWORD": "fake-password-value",
        "PYPI_TOKEN": "pypi-fake-token",
        "NPM_TOKEN": "npm-fake-token",
    }
    clean_env, removed_keys = build_scrubbed_env(raw_env)

    assert clean_env["BENIGN_SETTING"] == "keep-me"
    for secret_key in (
        "OPENAI_API_KEY",
        "GITHUB_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "JEV_API_KEY",
        "DATABASE_URL",
        "MY_CUSTOM_PASSWORD",
        "PYPI_TOKEN",
        "NPM_TOKEN",
    ):
        assert secret_key not in clean_env
        assert secret_key in removed_keys

    sandbox_root = tmp_path / "sandbox_root"
    forbidden = tmp_path / "forbidden_repo"
    forbidden.mkdir()

    safe = validate_sandbox_path("clean-bounty-slug", sandbox_root=sandbox_root, forbidden_roots=(forbidden,))
    assert safe.parent == sandbox_root.resolve()

    for bad_slug in ("../escape", "..\\escape", str(tmp_path / "abs"), "bad\x00slug"):
        with pytest.raises(ValueError):
            validate_sandbox_path(bad_slug, sandbox_root=sandbox_root, forbidden_roots=(forbidden,))

    with pytest.raises(ValueError):
        validate_sandbox_path("nested", sandbox_root=forbidden, forbidden_roots=(forbidden,))


def test_sandbox_solver_contributing_prepare_run_and_harvest(tmp_path: Path) -> None:
    from fractalpus.metabolic.sandbox_solver import (
        harvest_battle_forged_portal,
        inspect_contributing_guidelines,
        prepare_sandbox,
        run_sandbox_tests,
    )

    repo_with_contrib = tmp_path / "source_with_contrib"
    _init_git_repo(
        repo_with_contrib,
        {
            "CONTRIBUTING.md": (
                "# Contributing\n"
                "Please run pytest before submitting a pull request.\n"
                "All commits must include Signed-off-by (DCO).\n"
            ),
            "app.py": "def ok() -> bool:\n    return True\n",
        },
    )
    profile = inspect_contributing_guidelines(repo_with_contrib)
    assert profile.found is True
    assert profile.requires_tests is True
    assert profile.requires_dco_or_cla is True
    assert len(profile.summary_lines) > 0

    repo_no_contrib = tmp_path / "source_no_contrib"
    _init_git_repo(repo_no_contrib, {"app.py": "VALUE = 1\n"})
    missing_profile = inspect_contributing_guidelines(repo_no_contrib)
    assert missing_profile.found is False

    sandbox_root = tmp_path / "sandboxes"
    workspace = prepare_sandbox(
        repo_with_contrib,
        "contrib-clone",
        sandbox_root=sandbox_root,
    )
    assert workspace.repo_dir.is_dir()
    assert workspace.contributing.found is True
    _assert_valid_decision_effect(workspace.decision_effect)

    secrets = _fake_secrets()
    test_result = run_sandbox_tests(
        workspace.repo_dir,
        [
            sys.executable,
            "-c",
            "import os, sys; assert 'OPENAI_API_KEY' not in os.environ; print('ok')",
        ],
        base_env={
            "PATH": os.environ.get("PATH", ""),
            "OPENAI_API_KEY": secrets["sk"],
            "BENIGN_FLAG": "yes",
        },
    )
    assert test_result.passed is True
    assert test_result.exit_code == 0
    assert "OPENAI_API_KEY" in test_result.scrubbed_env_keys

    win_path = _fake_win_path()
    portal = harvest_battle_forged_portal(
        portal_name="repro-probe",
        target_repo="example-org/contrib-lib",
        workflow_steps=[
            {"cmd": f"pytest {win_path}", "note": f"token={secrets['ghp']}"},
        ],
        outcome_status="DISCARDED_NO_POC",
    )
    assert portal["schema"] == "smartscript.v2"
    assert portal["zero_secret_verified"] is True
    assert portal["genius_capsule_ready"] is True
    assert portal["outcome_status"] == "DISCARDED_NO_POC"
    serialized = str(portal)
    assert win_path not in serialized
    assert secrets["ghp"] not in serialized
    _assert_valid_decision_effect(portal["decision_effect"])


# ---------------------------------------------------------------------------
# D. triple_lock_gate
# ---------------------------------------------------------------------------


def test_triple_lock_gate_lock1_verification() -> None:
    from fractalpus.metabolic.triple_lock_gate import evaluate_lock1

    verified_poc = {
        "status": "VERIFIED_POC",
        "unpatched_fail_count": 3,
        "patched_pass_count": 3,
        "required_runs": 3,
    }
    passing_tests = {"passed": True, "exit_code": 0}
    failing_tests = {"passed": False, "exit_code": 1}

    assert evaluate_lock1(poc_receipt=verified_poc).passed is True
    assert evaluate_lock1(test_result=passing_tests).passed is True
    assert evaluate_lock1(test_result=passing_tests, poc_receipt=verified_poc).passed is True

    assert evaluate_lock1().passed is False
    assert evaluate_lock1(poc_receipt={"status": "DISCARDED_NO_POC", "unpatched_fail_count": 0, "patched_pass_count": 0}).passed is False
    assert evaluate_lock1(poc_receipt={"status": "DISCARDED_FLAKY_POC", "unpatched_fail_count": 2, "patched_pass_count": 2}).passed is False
    assert evaluate_lock1(test_result=failing_tests).passed is False
    assert evaluate_lock1(test_result=failing_tests, poc_receipt=verified_poc).passed is False
    assert evaluate_lock1(
        test_result=passing_tests,
        poc_receipt={"status": "DISCARDED_FLAKY_POC", "unpatched_fail_count": 1, "patched_pass_count": 1},
    ).passed is False


def test_triple_lock_gate_lock2_skeptic_and_deterministic_fallback() -> None:
    from fractalpus.metabolic.triple_lock_gate import (
        SEVEN_NOUL_AXES,
        evaluate_lock2_skeptic,
    )

    clean_diff = (
        "diff --git a/pkg/calc.py b/pkg/calc.py\n"
        "--- a/pkg/calc.py\n"
        "+++ b/pkg/calc.py\n"
        "@@ -1,2 +1,4 @@\n"
        " def safe_divide(a, b):\n"
        "+    if b == 0:\n"
        "+        return 0.0\n"
        "     return a / b\n"
    )

    all_act = {
        axis: {"outcome": "act", "score": 0.92, "rationale": "verified"}
        for axis in SEVEN_NOUL_AXES
    }
    passed = evaluate_lock2_skeptic(
        diff_text=clean_diff,
        changed_files=("pkg/calc.py",),
        allowed_scope_files=("pkg/calc.py",),
        skeptic_evaluator=lambda _d, _f: all_act,
    )
    assert passed.passed is True
    assert passed.overall_outcome == "act"
    assert {v.axis for v in passed.noul_verdicts} == set(SEVEN_NOUL_AXES)
    assert all(v.outcome == "act" for v in passed.noul_verdicts)

    # Reject if ANY noul returns hold or escalate.
    one_hold = dict(all_act)
    one_hold[SEVEN_NOUL_AXES[0]] = {"outcome": "hold", "score": 0.4, "rationale": "not reproducible"}
    held = evaluate_lock2_skeptic(
        diff_text=clean_diff,
        changed_files=("pkg/calc.py",),
        allowed_scope_files=("pkg/calc.py",),
        skeptic_evaluator=lambda _d, _f: one_hold,
    )
    assert held.passed is False
    assert held.overall_outcome == "hold"

    one_escalate = dict(all_act)
    one_escalate[SEVEN_NOUL_AXES[-1]] = {"outcome": "escalate", "score": 0.2, "rationale": "needs review"}
    escalated = evaluate_lock2_skeptic(
        diff_text=clean_diff,
        changed_files=("pkg/calc.py",),
        allowed_scope_files=("pkg/calc.py",),
        skeptic_evaluator=lambda _d, _f: one_escalate,
    )
    assert escalated.passed is False
    assert escalated.overall_outcome == "escalate"

    # Reject unrelated files outside allowed_scope_files.
    out_of_scope = evaluate_lock2_skeptic(
        diff_text=clean_diff,
        changed_files=("pkg/calc.py", "unrelated/extra.py"),
        allowed_scope_files=("pkg/calc.py",),
        skeptic_evaluator=lambda _d, _f: all_act,
    )
    assert out_of_scope.passed is False
    assert "unrelated/extra.py" in out_of_scope.unrelated_files

    # Reject lockfile churn bloat.
    lockfile_churn = evaluate_lock2_skeptic(
        diff_text=clean_diff,
        changed_files=("pkg/calc.py", "package-lock.json"),
        allowed_scope_files=("pkg/calc.py",),
        skeptic_evaluator=lambda _d, _f: all_act,
    )
    assert lockfile_churn.passed is False
    assert "package-lock.json" in lockfile_churn.unrelated_files

    # Deterministic fallback rejects empty diff, slop tokens, and dynamic cap pattern.
    empty_res = evaluate_lock2_skeptic(diff_text="", changed_files=())
    assert empty_res.passed is False

    todo_token = "TO" + "DO: fix"
    slop_diff = f"+++ b/pkg/calc.py\n+    # {todo_token}\n+    breakpoint()\n"
    slop_res = evaluate_lock2_skeptic(
        diff_text=slop_diff,
        changed_files=("pkg/calc.py",),
        allowed_scope_files=("pkg/calc.py",),
    )
    assert slop_res.passed is False

    cap_token = "HARD_" + "CAP_DEMO"
    cap_diff = f"+++ b/pkg/calc.py\n+{cap_token} = 4\n"
    cap_res = evaluate_lock2_skeptic(
        diff_text=cap_diff,
        changed_files=("pkg/calc.py",),
        allowed_scope_files=("pkg/calc.py",),
    )
    assert cap_res.passed is False


def test_triple_lock_gate_tier_b_block_and_full_verdict() -> None:
    from fractalpus.metabolic.triple_lock_gate import (
        TierBExternalActionBlockedError,
        assert_tier_b_submission_blocked,
        evaluate_triple_lock,
    )

    for denied in (False, "yes", 1, None):
        with pytest.raises(TierBExternalActionBlockedError):
            assert_tier_b_submission_blocked(
                action="post_github_pr",
                human_confirmed=denied,  # type: ignore[arg-type]
            )

    assert_tier_b_submission_blocked(action="post_github_pr", human_confirmed=True)

    clean_diff = (
        "diff --git a/pkg/calc.py b/pkg/calc.py\n"
        "--- a/pkg/calc.py\n"
        "+++ b/pkg/calc.py\n"
        "@@ -1,2 +1,4 @@\n"
        " def safe_divide(a, b):\n"
        "+    if b == 0:\n"
        "+        return 0.0\n"
        "     return a / b\n"
    )
    approved = evaluate_triple_lock(
        candidate_id="cand-approved",
        poc_receipt={
            "status": "VERIFIED_POC",
            "unpatched_fail_count": 3,
            "patched_pass_count": 3,
            "required_runs": 3,
        },
        test_result={"passed": True, "exit_code": 0},
        diff_text=clean_diff,
        changed_files=("pkg/calc.py",),
        allowed_scope_files=("pkg/calc.py",),
    )
    assert approved.approved_for_founder_queue is True
    assert approved.lock3.automated_external_post_blocked is True
    assert approved.lock3.requires_human_click is True
    assert approved.lock3.dossier_ready is True
    _assert_valid_decision_effect(approved.decision_effect)

    rejected = evaluate_triple_lock(
        candidate_id="cand-rejected",
        poc_receipt={"status": "DISCARDED_FLAKY_POC", "unpatched_fail_count": 1, "patched_pass_count": 2},
        diff_text=clean_diff,
        changed_files=("pkg/calc.py",),
        allowed_scope_files=("pkg/calc.py",),
    )
    assert rejected.approved_for_founder_queue is False
    assert rejected.lock3.dossier_ready is False
    _assert_valid_decision_effect(rejected.decision_effect)


# ---------------------------------------------------------------------------
# E. r7_submission_dossier
# ---------------------------------------------------------------------------


def test_r7_submission_dossier_sanitize_public_text() -> None:
    from fractalpus.metabolic.r7_submission_dossier import sanitize_public_text

    secrets = _fake_secrets()
    win_path = _fake_win_path()
    mac_path = _fake_mac_path()
    linux_path = _fake_linux_path()

    raw = " | ".join(
        [
            win_path,
            mac_path,
            linux_path,
            secrets["bearer"],
            secrets["sk"],
            secrets["ghp"],
            secrets["ghpat"],
            secrets["aiza"],
            secrets["xoxb"],
            secrets["akia"],
        ]
    )
    cleaned = sanitize_public_text(raw)

    for leaked in (
        win_path,
        mac_path,
        linux_path,
        secrets["sk"],
        secrets["ghp"],
        secrets["ghpat"],
        secrets["aiza"],
        secrets["xoxb"],
        secrets["akia"],
    ):
        assert leaked not in cleaned
    assert secrets["bearer"].split(" ", 1)[1] not in cleaned


def test_r7_submission_dossier_render_and_write_atomic(tmp_path: Path) -> None:
    from fractalpus.metabolic.r7_submission_dossier import (
        SubmissionDossierEntry,
        render_r7_submission_queue_html,
        write_r7_submission_queue,
    )
    from fractalpus.metabolic.triple_lock_gate import evaluate_triple_lock

    secrets = _fake_secrets()
    win_path = _fake_win_path()
    clean_diff = (
        "diff --git a/pkg/calc.py b/pkg/calc.py\n"
        "--- a/pkg/calc.py\n"
        "+++ b/pkg/calc.py\n"
        "@@ -1,2 +1,4 @@\n"
        " def safe_divide(a, b):\n"
        "+    if b == 0:\n"
        "+        return 0.0\n"
        "     return a / b\n"
    )
    verdict_obj = evaluate_triple_lock(
        candidate_id="cand-html-ok",
        poc_receipt={
            "status": "VERIFIED_POC",
            "unpatched_fail_count": 3,
            "patched_pass_count": 3,
            "required_runs": 3,
        },
        diff_text=clean_diff,
        changed_files=("pkg/calc.py",),
        allowed_scope_files=("pkg/calc.py",),
    )
    verdict_dict = {
        "approved_for_founder_queue": False,
        "lock1": {"passed": False, "kind": "deterministic_poc"},
        "lock2": {"passed": True, "overall_outcome": "act"},
        "lock3": {
            "passed": True,
            "automated_external_post_blocked": True,
            "requires_human_click": True,
            "dossier_ready": False,
        },
        "rejection_reasons": ["Flaky reproduction"],
    }

    entries = [
        SubmissionDossierEntry(
            candidate_id="cand-html-ok",
            title="<script>alert(1)</script> Fix zero division",
            target_repo="example-org/calc",
            target_url="https://example.com/example-org/calc/issues/42",
            bounty_usd=500.0,
            verdict=verdict_obj,
            patch_summary=f"Guarded zero division from {win_path}",
            test_receipt_summary=f"3/3 fail -> 3/3 pass token={secrets['sk']}",
            suggested_pr_body=f"PR body without {secrets['ghp']}",
            copy_command="git apply patch.diff",
        ),
        SubmissionDossierEntry(
            candidate_id="cand-html-rej",
            title="Blocked candidate",
            target_repo="example-org/other",
            target_url="javascript:alert(2)",
            bounty_usd=250.0,
            verdict=verdict_dict,
            patch_summary="Summary",
            test_receipt_summary="Flaky",
            suggested_pr_body="Body",
        ),
    ]

    html_out = render_r7_submission_queue_html(entries)
    assert (
        "Human Click Required — Zero Auto-Submit" in html_out
        or "Human Click Required &mdash; Zero Auto-Submit" in html_out
    )
    assert "PASS" in html_out
    assert "REJECTED" in html_out
    assert "Lock 1" in html_out
    assert "Lock 2" in html_out
    assert "Lock 3" in html_out
    assert "<script>alert(1)</script>" not in html_out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_out
    assert 'href="javascript:' not in html_out.lower()
    assert win_path not in html_out
    assert secrets["sk"] not in html_out
    assert secrets["ghp"] not in html_out
    assert not re.search(r'<script[^>]+src=["\']https?://', html_out, flags=re.IGNORECASE)
    assert not re.search(r'<link[^>]+href=["\']https?://', html_out, flags=re.IGNORECASE)
    assert "@import" not in html_out.lower()

    out_path = tmp_path / "queue.html"
    written_path, decision_effect = write_r7_submission_queue(entries, output_path=out_path)
    assert written_path == out_path
    assert out_path.is_file()
    assert list(tmp_path.glob("*.tmp")) == []
    _assert_valid_decision_effect(decision_effect)
    delta = decision_effect["behavioral_delta"]
    assert delta["output_exists"] is True
    assert delta["bytes_written"] == out_path.stat().st_size
    assert delta["bytes_written"] > 0
    assert delta["entries_rendered"] == len(entries)
    assert delta["changed"] is True


def test_decision_effect_gates_reject_incomplete_or_self_certified_records() -> None:
    """Negative test: missing behavioral_delta or self-certified consumer must earn 0.0 credit."""
    missing_delta = {
        "schema": "DecisionEffectV1",
        "producer_id": "metabolic.bounty_scout",
        "consumer_id": "metabolic.sandbox_solver",
        "default_on": True,
        "activation_mode": "default_on",
        "activation_mechanism": "metabolic.bounty_scout.rank_opportunities_ev_voi",
        "provenance": "live_execution",
        "crashes": 0,
        "state": "EFFECTIVE",
    }
    res_missing = evaluate_decision_effect_gates(missing_delta)
    assert res_missing["operational_credit"] == 0.0
    assert res_missing["gates"]["behavioral_delta_receipt"] is False
    assert "missing_behavioral_delta_receipt" in res_missing["gate_failures"]

    self_certified = {
        "schema": "DecisionEffectV1",
        "producer_id": "metabolic.triple_lock_gate",
        "consumer_id": "metabolic.triple_lock_gate",
        "default_on": True,
        "activation_mode": "default_on",
        "activation_mechanism": "metabolic.triple_lock_gate.evaluate_triple_lock",
        "provenance": "live_execution",
        "crashes": 0,
        "state": "EFFECTIVE",
        "behavioral_delta": {"changed": True},
    }
    res_self = evaluate_decision_effect_gates(self_certified)
    assert res_self["operational_credit"] == 0.0
    assert res_self["gates"]["identified_consumer"] is False
    assert "consumer_matches_producer" in res_self["gate_failures"]
