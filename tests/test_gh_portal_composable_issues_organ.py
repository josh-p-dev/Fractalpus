"""Domain tests for the composable ``gh-portal`` 3-gear GitHub issues & mega-epics organ."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import fractalpus.commands as fractalpus_commands
from fractalpus.board.gh_portal import (
    compute_dedup_candidates,
    gh_create_issue,
    gh_link_sub_issue,
    plan_mega_epic,
    score_atomicity_and_priority_jev,
    screen_duplicates_jev,
    scrub_issue_payload,
    validate_mega_epic_plan,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_scrub_issue_payload_redacts_secrets_and_user_home_paths() -> None:
    tok_sk = "sk-" + "proj-1234567890abcdef"
    tok_aiza = "AIza" + "SyD1234567890abcdefg"
    tok_ghp = "ghp_" + "1234567890abcdef123456"
    tok_pat = "github_pat_" + "1234567890abcdef_xyz"
    tok_xox = "xoxb-" + "123456-789012-abcdef"
    tok_jwt = "eyJhbGciOiJIUzI1NiJ9" + ".payload.sig"
    win_home = "C:" + "\\Users\\" + "alice"
    mac_home = "/Us" + "ers/" + "alice"
    lin_home = "/ho" + "me/" + "bob"

    raw_title = f"Leak {tok_sk} and {win_home}\\repo"
    raw_body = (
        f"Google key {tok_aiza}\n"
        f"GitHub {tok_ghp} and {tok_pat}\n"
        f"Slack {tok_xox}\n"
        f"Auth: Bearer {tok_jwt}\n"
        f"Mac: {mac_home}/dev/app and Linux: {lin_home}/work\n"
    )
    res = scrub_issue_payload(raw_title, raw_body)
    assert res.changed is True
    for forbidden in (
        tok_sk,
        tok_aiza,
        tok_ghp,
        tok_pat,
        tok_xox,
        "eyJhbGciOiJIUzI1NiJ9",
        "alice",
        "bob",
    ):
        assert forbidden not in res.title
        assert forbidden not in res.body
    assert "[REDACTED_SECRET]" in res.title
    assert "<USER_HOME>" in res.title
    assert "<USER_HOME>" in res.body
    assert len(res.redactions) >= 8


def test_gh_create_issue_dry_run_scrubs_and_rejects_disallowed_labels() -> None:
    tok_ghp = "ghp_" + "1234567890abcdef123456"
    lin_home = "/ho" + "me/" + "devuser"
    dry = gh_create_issue(
        f"Fix token {tok_ghp}",
        f"Seen at {lin_home}/project/app.py",
        labels=("type:bug", "priority:P1"),
        repo="josh-p-dev/Fractalpus",
        dry_run=True,
    )
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert tok_ghp not in dry["title"]
    assert "devuser" not in dry["body"]
    assert dry["argv"][:3] == ["gh", "issue", "create"]

    with pytest.raises(ValueError, match="Disallowed label"):
        gh_create_issue("Valid", "Body", labels=("evil:unlisted",), dry_run=True)

    link_dry = gh_link_sub_issue(100, 101, repo="josh-p-dev/Fractalpus", dry_run=True)
    assert link_dry["ok"] is True
    assert link_dry["dry_run"] is True
    assert link_dry["method"] == "native_addSubIssue"
    assert link_dry["argv"][:5] == [
        "gh",
        "api",
        "graphql",
        "-H",
        "GraphQL-Features: sub_issues",
    ]


def test_compute_dedup_candidates_ranks_exact_and_jaccard() -> None:
    existing = [
        {"number": 10, "title": "Completely unrelated CSS margin", "body": "padding flex"},
        {"number": 20, "title": "Merge train lock race handling", "body": "atomic lockfile"},
        {"number": 30, "title": "Fix race condition in merge train lock!", "body": "exact title"},
    ]
    cands = compute_dedup_candidates(
        "Fix race condition in merge train lock",
        "Adds atomic lockfile handling for merge train",
        existing,
        top_n=2,
    )
    assert len(cands) == 2
    assert cands[0].number == 30
    assert cands[0].exact_title_match is True
    assert cands[0].score == 1.0
    assert cands[1].number == 20


def test_validate_mega_epic_plan_enforces_schema_disjoint_files_and_labels() -> None:
    valid_plan = {
        "epic_title": "[MEGA] Composable Board Organ",
        "epic_body": "## Strategic Objective\nShip 3-gear board organ.",
        "labels": ["type:mega-epic", "level:L0", "status:ready"],
        "sub_issues": [
            {
                "title": "Add S0 scrubber",
                "body": "Scrubs secrets and paths.",
                "labels": ["type:feature", "priority:P0", "gear:S0"],
                "priority": "p0",
                "disjoint_files": ["fractalpus/board/gh_portal.py"],
            },
            {
                "title": "Add CLI command",
                "body": "Adds pipeable CLI.",
                "labels": ["type:feature", "priority:P1", "gear:S0"],
                "priority": "p1",
                "disjoint_files": ["fractalpus/commands/gh_portal_cmd.py"],
            },
        ],
    }
    assert validate_mega_epic_plan(valid_plan) == []

    bad_plan = {
        "epic_title": "[MEGA] Bad Plan",
        "epic_body": "Body",
        "labels": ["type:mega-epic"],
        "sub_issues": [
            {
                "title": "Dup Title",
                "body": "One",
                "labels": ["not:allowed"],
                "priority": "p9",
                "disjoint_files": ["a.py", "../escape.py"],
            },
            {
                "title": "dup title!",
                "body": "Two",
                "labels": ["type:bug"],
                "priority": "p1",
                "disjoint_files": ["a.py"],
            },
        ],
    }
    errors = validate_mega_epic_plan(bad_plan)
    assert any("disallowed label" in e for e in errors)
    assert any("priority" in e for e in errors)
    assert any("duplicate title" in e for e in errors)
    assert any("overlap" in e for e in errors)
    assert any("invalid relative path" in e for e in errors)


def test_screen_duplicates_jev_single_request_noul_fanout_and_fail_open() -> None:
    calls: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []

    def fake_jev(state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
        calls.append((state, questions))
        return {
            "answers": {
                "dup_101": {"probability": 0.12},
                "dup_202": {"probability": 0.91},
            }
        }

    top = [
        {"number": 101, "title": "Other issue", "score": 0.2},
        {"number": 202, "title": "Matching issue", "score": 0.65},
    ]
    res = screen_duplicates_jev("Matching issue", "Details", top, jev_fn=fake_jev)
    assert len(calls) == 1
    assert [q["type"] for q in calls[0][1]] == ["noul", "noul"]
    assert res.gear_used == "S1_jev"
    assert res.is_duplicate is True
    assert res.best_match is not None and res.best_match.number == 202
    assert res.probability == 0.91

    def failing_jev(_state: dict[str, Any], _questions: list[dict[str, Any]]) -> dict[str, Any]:
        raise RuntimeError("jev offline")

    fallback = screen_duplicates_jev("Matching issue", "Details", top, jev_fn=failing_jev)
    assert fallback.gear_used == "S0_fallback"
    assert fallback.best_match is not None and fallback.best_match.number == 202
    assert fallback.error is not None


def test_score_atomicity_and_priority_jev_cyclic_choice_and_fail_open() -> None:
    seen_questions: list[dict[str, Any]] = []

    def fake_jev(_state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
        seen_questions.extend(questions)
        return {
            "answers": {
                "priority_perm_0": {"probabilities": {"p0": 0.8, "p1": 0.15, "p2": 0.05}},
                "priority_perm_1": {"probabilities": {"p1": 0.2, "p2": 0.05, "p0": 0.75}},
                "priority_perm_2": {"probabilities": {"p2": 0.05, "p0": 0.85, "p1": 0.1}},
                "is_atomic": {"probability": 0.88},
            }
        }

    res = score_atomicity_and_priority_jev(
        "Fix critical crash",
        "Acceptance criteria: - [ ] unit test passes",
        jev_fn=fake_jev,
    )
    choice_qs = [q for q in seen_questions if q["type"] == "choice"]
    noul_qs = [q for q in seen_questions if q["type"] == "noul"]
    assert len(choice_qs) == 3
    assert [list(q["criteria"]) for q in choice_qs] == [
        ["p0", "p1", "p2"],
        ["p1", "p2", "p0"],
        ["p2", "p0", "p1"],
    ]
    assert len(noul_qs) == 1
    assert res.gear_used == "S1_jev"
    assert res.priority == "p0"
    assert res.is_atomic is True
    assert res.atomicity_probability == 0.88

    def failing_jev(_state: dict[str, Any], _questions: list[dict[str, Any]]) -> dict[str, Any]:
        raise RuntimeError("jev timeout")

    fb = score_atomicity_and_priority_jev(
        "Critical security blocker",
        "Acceptance criteria: - [ ] add test",
        jev_fn=failing_jev,
    )
    assert fb.gear_used == "S0_fallback"
    assert fb.priority == "p0"
    assert fb.is_atomic is True


def test_plan_mega_epic_with_llm_and_deterministic_fallback() -> None:
    def fake_llm(_sys: str, _usr: str) -> str:
        return json.dumps(
            {
                "epic_title": "[MEGA] Harden CI Pipeline",
                "epic_body": "## Strategic Objective\nMake CI deterministic.",
                "labels": ["type:mega-epic", "level:L0", "status:ready"],
                "sub_issues": [
                    {
                        "title": "Pin cache keys",
                        "body": "Pin hashFiles cache keys.",
                        "labels": ["type:hygiene", "priority:P1", "gear:S0"],
                        "priority": "p1",
                        "disjoint_files": [".github/workflows/ci.yml"],
                        "gear_tag": "S0",
                    }
                ],
            }
        )

    plan = plan_mega_epic("Harden CI pipeline", llm_fn=fake_llm)
    assert plan.gear_used == "S2_deepseek"
    assert validate_mega_epic_plan(plan) == []
    assert plan.epic_title == "[MEGA] Harden CI Pipeline"

    def broken_llm(_sys: str, _usr: str) -> str:
        raise RuntimeError("openrouter down")

    fb = plan_mega_epic("Split flaky integration tests", llm_fn=broken_llm)
    assert fb.gear_used == "S0_fallback"
    assert validate_mega_epic_plan(fb) == []


def test_cli_gh_portal_dry_run_pipe_end_to_end() -> None:
    tok_sk = "sk-" + "proj-999999999999"
    win_home = "C:" + "\\Users\\" + "secretuser"
    proc_file = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "gh-portal",
            "file-issue",
            "--title",
            f"Fix secret redaction in scrubber for token {tok_sk}",
            "--body",
            (
                f"Scoped single-file fix in fractalpus/gh_portal.py for path {win_home}\\code.\n"
                "Acceptance criteria:\n"
                "- [ ] Redact API keys and local Windows home paths\n"
                "- [ ] Unit tests pass"
            ),
            "--label",
            "type:bug",
            "--epic",
            "42",
            "--dry-run",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_file.returncode == 0, proc_file.stderr
    data = json.loads(proc_file.stdout)
    assert data["issue"]["dry_run"] is True
    assert tok_sk not in data["issue"]["title"]
    assert "secretuser" not in data["issue"]["body"]
    assert data["link"]["epic_number"] == 42

    proc_plan = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "gh-portal",
            "plan",
            "--prompt",
            "Build composable gh-portal organ",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_plan.returncode == 0, proc_plan.stderr

    proc_mint = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "gh-portal",
            "mint-epic",
            "--input",
            "-",
            "--dry-run",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        input=proc_plan.stdout,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_mint.returncode == 0, proc_mint.stderr
    minted = json.loads(proc_mint.stdout)
    assert minted["ok"] is True
    assert minted["epic"]["dry_run"] is True
    assert len(minted["sub_issues"]) >= 1


def test_live_entrypoint_registration_in_fractalpus_commands(capsys: pytest.CaptureFixture[str]) -> None:
    registry = fractalpus_commands.discover_commands()
    assert "gh-portal" in registry
    spec = registry["gh-portal"]
    assert spec.register_parser is not None
    assert spec.handler is not None

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)
    ns = parser.parse_args(
        ["gh-portal", "plan", "--prompt", "Verify live entrypoint registration", "--json"]
    )
    rc = spec.handler(ns)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["schema_version"] == "MegaEpicPlanV1"
    assert validate_mega_epic_plan(out) == []

