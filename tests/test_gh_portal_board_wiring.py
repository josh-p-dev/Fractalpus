"""Behavioral wiring tests for gh-portal & board CLI (#3388, #3389, #3390).

Covers:
1. #3388 (`fractalpus board create` / `gh_board.main(["create", ...])`):
   - Paraphrased duplicate caught via Gear-0 Jaccard + Gear-1 Jev `Noul` fan-out
     and blocked BEFORE `gh issue create`.
   - `--no-dedup` skips dedup completely (neither `gh issue list` nor
     `screen_duplicates_jev` called), while Gear-0 secret/home-path guard STILL blocks.
   - `--force` (and `--allow-duplicate`) overrides the duplicate block and proceeds
     to `gh issue create`.
   - Fail-open to S0 when Jev is unavailable (still blocks exact-title / high-Jaccard
     duplicate without crashing).
2. #3389 (`score_atomicity_and_priority_jev` & cyclic choice permutation):
   - 3-way cyclic choice permutation eliminates positional/choice-order drift.
   - Non-atomic issue & atomic issue scoring via `Noul`.
   - Fail-open deterministic S0 fallback when Jev raises or is unavailable.
3. #3390 (`python -m fractalpus board plan-epic --dry-run ...`):
   - Real CLI subprocess with a prompt containing fake secret & fake home path
     produces exit code 0, schema-valid `MegaEpicPlanV1` JSON on stdout, scrubbed
     secrets/home paths, allowlisted labels, disjoint files, and zero GitHub mutations.
   - `gh_board.main(["plan-epic", "--dry-run", "--prompt", ""])` returns exit code 2
     with error JSON.
   - `gh_board.main(["plan-epic", "--input", "-", "--dry-run"])` reads stdin cleanly
     and produces schema-valid JSON.
"""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus import board_cells
from fractalpus.board import gh_portal
from fractalpus.board.gh_portal import (
    SAFE_LABEL_ALLOWLIST,
    score_atomicity_and_priority_jev,
    screen_duplicates_jev,
    validate_mega_epic_plan,
)
from fractalpus.board_cells import _common, lifecycle, subissues
from fractalpus.board_cells.intake_guard import (
    DuplicateIssueError,
    IntakeGuardError,
)
WORKTREE_ROOT = Path(__file__).resolve().parent.parent


def _load_gh_board():
    cached = sys.modules.get("scripts.gh_board")
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(
        "scripts.gh_board",
        WORKTREE_ROOT / "scripts" / "gh_board.py",
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load spec for {WORKTREE_ROOT / 'scripts' / 'gh_board.py'}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["scripts.gh_board"] = module
    spec.loader.exec_module(module)
    return module


gh_board = _load_gh_board()


def _synth_sk() -> str:
    return "sk-" + "WiringTestSecret0123456789"


def _synth_win_home() -> str:
    return "C:\\" + "Users\\" + "synth_wiring_user\\repo\\notes.txt"


def _patch_gh(
    monkeypatch: pytest.MonkeyPatch,
    calls: list[list[str]],
    handler=None,
) -> None:
    """Patch run_gh across board_cells and the gh_board facade."""

    def _fake_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        calls.append(list(args))
        if handler is not None:
            return handler(args, stdin_text)
        if args[:2] == ["issue", "list"]:
            return "[]"
        if args[:2] == ["issue", "create"]:
            return "https://github.com/org/repo/issues/201"
        if args[:2] == ["issue", "view"] and len(args) >= 3:
            num = int(args[2])
            return json.dumps(
                {
                    "id": f"I_node_{num}",
                    "number": num,
                    "url": f"https://github.com/org/repo/issues/{num}",
                    "labels": [{"name": "status:ready"}],
                }
            )
        return ""

    monkeypatch.setattr(_common, "run_gh", _fake_run_gh)
    monkeypatch.setattr(lifecycle, "run_gh", _fake_run_gh)
    monkeypatch.setattr(subissues, "run_gh", _fake_run_gh)
    facade = board_cells.get_facade_module()
    if facade is not None and hasattr(facade, "run_gh"):
        monkeypatch.setattr(facade, "run_gh", _fake_run_gh)
    monkeypatch.setattr(gh_board, "run_gh", _fake_run_gh)


# ---------------------------------------------------------------------------
# #3388: board create dedup, --no-dedup, --force / --allow-duplicate, fail-open
# ---------------------------------------------------------------------------


def test_3388_create_catches_paraphrased_duplicate_via_jev_and_blocks_gh_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = [
        {
            "number": 314,
            "title": "Prevent API key leakage in gh issue create",
            "body": "Scrub tokens and home paths before invoking gh CLI.",
            "url": "https://github.com/org/repo/issues/314",
            "labels": [],
        }
    ]
    calls: list[list[str]] = []

    def _handler(args: list[str], _stdin: str | None) -> str:
        if args[:2] == ["issue", "list"]:
            return json.dumps(existing)
        if args[:2] == ["issue", "create"]:
            raise AssertionError("gh issue create must NOT be called for duplicate")
        return ""

    _patch_gh(monkeypatch, calls, handler=_handler)
    jev_calls: list[list[dict[str, Any]]] = []

    def _fake_jev_ask_pack(
        state: dict[str, Any],
        questions: list[dict[str, Any]],
        **kwargs: Any,
    ) -> Any:
        jev_calls.append(list(questions))
        return type(
            "Resp",
            (),
            {
                "status": "ok",
                "answers": {"dup_314": {"probability": 0.93}},
            },
        )()

    monkeypatch.setattr("fractalpus.jev_adapter.ask_pack", _fake_jev_ask_pack)

    with pytest.raises(DuplicateIssueError) as exc_info:
        gh_board.main(
            [
                "create",
                "-R",
                "org/repo",
                "--title",
                "Block secret tokens when invoking gh issue create",
                "--body",
                "Stop API key leakage before gh CLI runs.",
                "--label",
                "type:bug",
            ]
        )

    assert "#314" in str(exc_info.value)
    assert exc_info.value.gear_used == "S1_jev"
    assert len(jev_calls) == 1
    assert any(q["id"] == "dup_314" and q["type"] == "noul" for q in jev_calls[0])
    assert all(c[:2] != ["issue", "create"] for c in calls)


def test_3388_no_dedup_skips_dedup_but_gear0_still_blocks_secrets(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[list[str]] = []
    _patch_gh(monkeypatch, calls)

    def _should_not_call_screen(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("screen_duplicates_jev must NOT be called with --no-dedup")

    monkeypatch.setattr(gh_portal, "screen_duplicates_jev", _should_not_call_screen)

    # 1. Clean payload with --no-dedup skips gh issue list and proceeds to create.
    rc = gh_board.main(
        [
            "create",
            "-R",
            "org/repo",
            "--title",
            "Standalone task without dedup",
            "--body",
            "Clean body text.",
            "--label",
            "type:feature",
            "--no-dedup",
        ]
    )
    assert rc == 0
    assert all(c[:2] != ["issue", "list"] for c in calls)
    assert any(c[:2] == ["issue", "create"] for c in calls)
    out = json.loads(capsys.readouterr().out)
    assert out["number"] == 201

    # 2. Secret payload with --no-dedup is STILL blocked by Gear-0 guard before gh.
    calls.clear()
    with pytest.raises(IntakeGuardError) as exc_info:
        gh_board.main(
            [
                "create",
                "-R",
                "org/repo",
                "--title",
                "Unsafe task with --no-dedup",
                "--body",
                f"Leaking secret {_synth_sk()} and {_synth_win_home()}",
                "--no-dedup",
            ]
        )
    assert "openai_sk" in exc_info.value.violations
    assert _synth_sk() not in str(exc_info.value)
    assert calls == []


@pytest.mark.parametrize("override_flag", ["--force", "--allow-duplicate"])
def test_3388_force_and_allow_duplicate_override_block(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    override_flag: str,
) -> None:
    existing = [
        {
            "number": 42,
            "title": "Fix widget parser edge case",
            "body": "Handles empty input cleanly.",
            "url": "https://github.com/org/repo/issues/42",
            "labels": [],
        }
    ]
    calls: list[list[str]] = []

    def _handler(args: list[str], _stdin: str | None) -> str:
        if args[:2] == ["issue", "list"]:
            return json.dumps(existing)
        if args[:2] == ["issue", "create"]:
            return "https://github.com/org/repo/issues/202"
        if args[:2] == ["issue", "view"] and len(args) >= 3:
            num = int(args[2])
            return json.dumps(
                {
                    "id": f"I_node_{num}",
                    "number": num,
                    "url": f"https://github.com/org/repo/issues/{num}",
                    "labels": [{"name": "status:ready"}],
                }
            )
        return ""

    _patch_gh(monkeypatch, calls, handler=_handler)
    # Force S0 fallback so exact title match triggers duplicate detection reliably.
    monkeypatch.setattr(
        "fractalpus.jev_adapter.ask_pack",
        lambda state, questions, **kwargs: type(
            "R", (), {"status": "fallback", "fallback_reason": "unkeyed"}
        )(),
    )

    rc = gh_board.main(
        [
            "create",
            "-R",
            "org/repo",
            "--title",
            "Fix widget parser edge case",
            "--body",
            "Handles empty input cleanly.",
            override_flag,
        ]
    )
    assert rc == 0
    assert any(c[:2] == ["issue", "create"] for c in calls)
    payload = json.loads(capsys.readouterr().out)
    assert payload["number"] == 202


def test_3388_jev_unavailable_fails_open_to_s0_exact_title_dedup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = [
        {
            "number": 99,
            "title": "Normalize board status label transitions",
            "body": "Ensure atomic status:* label swap.",
            "url": "https://github.com/org/repo/issues/99",
            "labels": [],
        }
    ]
    calls: list[list[str]] = []

    def _handler(args: list[str], _stdin: str | None) -> str:
        if args[:2] == ["issue", "list"]:
            return json.dumps(existing)
        if args[:2] == ["issue", "create"]:
            raise AssertionError("gh issue create must NOT be called on exact-title S0 match")
        return ""

    _patch_gh(monkeypatch, calls, handler=_handler)

    def _jev_boom(state: dict[str, Any], questions: list[dict[str, Any]], **kwargs: Any) -> Any:
        raise RuntimeError("jev_network_down")

    monkeypatch.setattr("fractalpus.jev_adapter.ask_pack", _jev_boom)

    with pytest.raises(DuplicateIssueError) as exc_info:
        gh_board.main(
            [
                "create",
                "-R",
                "org/repo",
                "--title",
                "Normalize board status label transitions",
                "--body",
                "Ensure atomic status:* label swap.",
            ]
        )

    assert "#99" in str(exc_info.value)
    assert exc_info.value.gear_used == "S0_fallback"
    assert all(c[:2] != ["issue", "create"] for c in calls)


def test_3388_screen_duplicates_jev_single_request_fanout() -> None:
    candidates = [
        {"number": 10, "title": "Add caching layer", "url": "", "score": 0.4},
        {"number": 20, "title": "Fix cache invalidation", "url": "", "score": 0.6},
        {"number": 30, "title": "Update README docs", "url": "", "score": 0.1},
    ]
    seen_requests: list[list[dict[str, Any]]] = []

    def _fake_jev(state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
        seen_requests.append(list(questions))
        return {
            "answers": {
                "dup_10": {"probability": 0.2},
                "dup_20": {"probability": 0.88},
                "dup_30": {"probability": 0.05},
            }
        }

    res = screen_duplicates_jev(
        "Cache invalidation bug",
        "Stale keys are not evicted.",
        candidates,
        threshold=0.75,
        jev_fn=_fake_jev,
    )
    assert len(seen_requests) == 1
    assert len(seen_requests[0]) == 3
    assert res.is_duplicate is True
    assert res.best_match is not None and res.best_match.number == 20
    assert res.probability == pytest.approx(0.88)
    assert res.gear_used == "S1_jev"


# ---------------------------------------------------------------------------
# #3389: score_atomicity_and_priority_jev 3-way cyclic choice permutation
# ---------------------------------------------------------------------------


def test_3389_cyclic_permutation_eliminates_positional_bias() -> None:
    """A jev_fn that always favors options[0] yields uniform 1/3 probabilities."""
    seen_perms: list[tuple[str, ...]] = []

    def _biased_jev(state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
        answers: dict[str, Any] = {}
        for q in questions:
            if q["type"] == "choice":
                opts = tuple(q["criteria"])
                seen_perms.append(opts)
                # Pure positional bias: index 0 gets 0.70, index 1 gets 0.20, index 2 gets 0.10.
                answers[q["id"]] = {
                    "probabilities": {
                        opts[0]: 0.70,
                        opts[1]: 0.20,
                        opts[2]: 0.10,
                    }
                }
            elif q["id"] == "is_atomic":
                answers["is_atomic"] = {"probability": 0.85}
        return {"answers": answers}

    res = score_atomicity_and_priority_jev(
        "Refactor parser module",
        "Scoped to 3 files with unit tests.",
        jev_fn=_biased_jev,
    )

    assert len(seen_perms) == 3
    assert set(seen_perms) == {
        ("p0", "p1", "p2"),
        ("p1", "p2", "p0"),
        ("p2", "p0", "p1"),
    }
    # Averaged across all 3 cyclic permutations, (0.70 + 0.20 + 0.10) / 3 == 0.3333
    assert res.priority_probabilities["p0"] == pytest.approx(0.3333, abs=1e-3)
    assert res.priority_probabilities["p1"] == pytest.approx(0.3333, abs=1e-3)
    assert res.priority_probabilities["p2"] == pytest.approx(0.3333, abs=1e-3)
    assert res.is_atomic is True
    assert res.atomicity_probability == pytest.approx(0.85)
    assert res.gear_used == "S1_jev"


def test_3389_cyclic_permutation_averages_distinct_probs_and_detects_non_atomic() -> None:
    def _distinct_jev(state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "answers": {
                "priority_perm_0": {"probs": {"p0": 0.6, "p1": 0.3, "p2": 0.1}},
                "priority_perm_1": {"probs": {"p0": 0.3, "p1": 0.6, "p2": 0.1}},
                "priority_perm_2": {"probs": {"p0": 0.1, "p1": 0.5, "p2": 0.4}},
                "is_atomic": {"probability": 0.22},
            }
        }

    res = score_atomicity_and_priority_jev(
        "Rewrite entire platform architecture",
        "Touch everything across all subsystems.",
        jev_fn=_distinct_jev,
    )
    assert res.priority_probabilities["p0"] == pytest.approx(round(1.0 / 3, 4), abs=1e-3)
    assert res.priority_probabilities["p1"] == pytest.approx(round(1.4 / 3, 4), abs=1e-3)
    assert res.priority_probabilities["p2"] == pytest.approx(round(0.6 / 3, 4), abs=1e-3)
    assert res.priority == "p1"
    assert res.is_atomic is False
    assert res.atomicity_probability == pytest.approx(0.22)
    assert res.gear_used == "S1_jev"


def test_3389_score_atomicity_fail_open_on_jev_error() -> None:
    def _boom(state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
        raise RuntimeError("jev_unavailable")

    res = score_atomicity_and_priority_jev(
        "Critical P0 outage in scheduler",
        "Acceptance criteria:\n- [ ] Restore service",
        jev_fn=_boom,
    )
    assert res.gear_used == "S0_fallback"
    assert res.priority == "p0"
    assert res.is_atomic is True
    assert res.error is not None and "RuntimeError" in res.error


def test_3389_bloated_five_subsystem_ticket_fails_with_split_recommendation() -> None:
    """A bloated 5-subsystem ticket fails the atomicity gate with structured split guidance."""
    title = "Overhaul auth, billing, cli, database, and frontend"
    body = "Acceptance criteria:\n- [ ] Migrate all five subsystems in one PR across 25 files."

    # 1. S0 fallback path flags bloat signals (>=3 subsystems / >20 files).
    def _jev_down(state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
        raise RuntimeError("jev_unavailable")

    s0_res = score_atomicity_and_priority_jev(title, body, jev_fn=_jev_down)
    assert s0_res.gear_used == "S0_fallback"
    assert s0_res.is_atomic is False
    assert s0_res.split_recommended is True
    assert isinstance(s0_res.split_recommendation, dict)
    s0_rec = s0_res.split_recommendation
    assert s0_rec["recommended"] is True
    assert isinstance(s0_rec["reason"], str) and s0_rec["reason"]
    assert isinstance(s0_rec["suggested_action"], str) and s0_rec["suggested_action"]
    assert {"auth", "billing", "cli", "database", "frontend"}.issubset(
        set(s0_rec["detected_subsystems"])
    )

    # 2. S1 Jev path attaches the same structured split guidance when is_atomic < 0.5.
    def _non_atomic_jev(state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "answers": {
                "priority_perm_0": {"probs": {"p0": 0.2, "p1": 0.6, "p2": 0.2}},
                "priority_perm_1": {"probs": {"p0": 0.2, "p1": 0.6, "p2": 0.2}},
                "priority_perm_2": {"probs": {"p0": 0.2, "p1": 0.6, "p2": 0.2}},
                "is_atomic": {"probability": 0.20},
            }
        }

    s1_res = score_atomicity_and_priority_jev(title, body, jev_fn=_non_atomic_jev)
    assert s1_res.gear_used == "S1_jev"
    assert s1_res.is_atomic is False
    assert s1_res.split_recommended is True
    assert isinstance(s1_res.split_recommendation, dict)
    assert {"auth", "billing", "cli", "database", "frontend"}.issubset(
        set(s1_res.split_recommendation["detected_subsystems"])
    )


def test_3389_gh_portal_file_issue_blocks_non_atomic_unless_force(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.commands import gh_portal_cmd

    monkeypatch.setattr(
        "fractalpus.jev_adapter.ask_pack",
        lambda state, questions, **kwargs: type(
            "R", (), {"status": "fallback", "fallback_reason": "unkeyed"}
        )(),
    )

    bloated_title = "Rewrite auth, billing, cli, database, and frontend"
    bloated_body = "Big bang rewrite touching 30 files across five subsystems."

    # Blocked with exit code 2 without --force
    rc_blocked = gh_portal_cmd.cmd_gh_portal(
        gh_portal_cmd.register_parser(
            __import__("argparse").ArgumentParser().add_subparsers()
        ).parse_args(
            [
                "file-issue",
                "--title",
                bloated_title,
                "--body",
                bloated_body,
                "--dry-run",
                "--json",
            ]
        )
    )
    assert rc_blocked == 2
    blocked_payload = json.loads(capsys.readouterr().out)
    assert blocked_payload["ok"] is False
    assert blocked_payload["blocked_by"] == "atomicity_gate"
    assert blocked_payload["split_recommendation"]["recommended"] is True

    # Allowed with --force (dry-run, zero GitHub mutations)
    rc_forced = gh_portal_cmd.cmd_gh_portal(
        gh_portal_cmd.register_parser(
            __import__("argparse").ArgumentParser().add_subparsers()
        ).parse_args(
            [
                "file-issue",
                "--title",
                bloated_title,
                "--body",
                bloated_body,
                "--dry-run",
                "--force",
                "--json",
            ]
        )
    )
    assert rc_forced == 0
    forced_payload = json.loads(capsys.readouterr().out)
    assert forced_payload["issue"]["ok"] is True
    assert forced_payload["issue"]["dry_run"] is True


def test_3389_gh_portal_mint_epic_blocks_non_atomic_unless_force(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.commands import gh_portal_cmd

    monkeypatch.setattr(
        "fractalpus.jev_adapter.ask_pack",
        lambda state, questions, **kwargs: type(
            "R", (), {"status": "fallback", "fallback_reason": "unkeyed"}
        )(),
    )

    plan_file = tmp_path / "bloated_plan.json"
    plan_file.write_text(
        json.dumps(
            {
                "schema_version": "MegaEpicPlanV1",
                "epic_title": "[MEGA] Platform Overhaul",
                "epic_body": "Coordinate multi-subsystem overhaul.",
                "labels": ["type:mega-epic", "level:L0", "status:ready"],
                "sub_issues": [
                    {
                        "title": "Rewrite auth, billing, cli, database, and frontend",
                        "body": "Touch 30 files across five subsystems in one issue.",
                        "labels": ["type:feature", "level:L2", "status:ready"],
                        "priority": "p1",
                        "disjoint_files": ["src/overhaul.py"],
                        "gear_tag": "S0",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # Blocked with exit code 2 without --force
    rc_blocked = gh_portal_cmd.cmd_gh_portal(
        gh_portal_cmd.register_parser(
            __import__("argparse").ArgumentParser().add_subparsers()
        ).parse_args(
            ["mint-epic", "--input", str(plan_file), "--dry-run", "--json"]
        )
    )
    assert rc_blocked == 2
    blocked_payload = json.loads(capsys.readouterr().out)
    assert blocked_payload["ok"] is False
    assert blocked_payload["blocked_by"] == "atomicity_gate"
    assert len(blocked_payload["atomicity_blocked"]) == 1
    assert blocked_payload["atomicity_blocked"][0]["split_recommendation"]["recommended"] is True

    # Allowed with --force (dry-run, zero GitHub mutations)
    rc_forced = gh_portal_cmd.cmd_gh_portal(
        gh_portal_cmd.register_parser(
            __import__("argparse").ArgumentParser().add_subparsers()
        ).parse_args(
            ["mint-epic", "--input", str(plan_file), "--dry-run", "--force", "--json"]
        )
    )
    assert rc_forced == 0
    forced_payload = json.loads(capsys.readouterr().out)
    assert forced_payload["ok"] is True
    assert len(forced_payload["sub_issues"]) == 1


# ---------------------------------------------------------------------------
# #3390: python -m fractalpus board plan-epic --dry-run
# ---------------------------------------------------------------------------


def test_3390_cli_plan_epic_dry_run_scrubs_secrets_and_emits_valid_plan() -> None:
    secret = _synth_sk()
    win_home = _synth_win_home()
    prompt = f"Build safe webhook retry queue using token {secret} from {win_home}"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "board",
            "plan-epic",
            "--dry-run",
            "--prompt",
            prompt,
        ],
        cwd=str(WORKTREE_ROOT),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    assert secret not in proc.stdout
    assert "synth_wiring_user" not in proc.stdout

    plan = json.loads(proc.stdout)
    assert plan["schema_version"] == "MegaEpicPlanV1"
    assert validate_mega_epic_plan(plan) == []

    for lbl in plan.get("labels", []):
        assert lbl in SAFE_LABEL_ALLOWLIST
    for sub in plan.get("sub_issues", []):
        for lbl in sub.get("labels", []):
            assert lbl in SAFE_LABEL_ALLOWLIST


def test_3390_plan_epic_empty_prompt_returns_exit_2_with_error_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = gh_board.main(["plan-epic", "--dry-run", "--prompt", ""])
    assert rc == 2
    out = capsys.readouterr().out.strip()
    payload = json.loads(out)
    assert payload.get("ok") is False or "error" in payload


def test_3390_plan_epic_reads_stdin_and_emits_schema_valid_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO("Create read-only telemetry exporter for queue depth metrics."),
    )
    rc = gh_board.main(["plan-epic", "--input", "-", "--dry-run"])
    assert rc == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["schema_version"] == "MegaEpicPlanV1"
    assert validate_mega_epic_plan(plan) == []


# ---------------------------------------------------------------------------
# Regression tests for Astra peer-review findings (P1/P2 fixes)
# ---------------------------------------------------------------------------


def test_jev_decision_shape_with_answer_dict_and_noul_key() -> None:
    """Real JevDecision exposes .answer['answers'] and noul entries use 'noul'."""
    from types import SimpleNamespace
    from fractalpus.board.gh_portal import (
        DedupCandidate,
        score_atomicity_and_priority_jev,
        screen_duplicates_jev,
    )

    real_decision_atom = SimpleNamespace(
        status="ok",
        answer={
            "answers": {
                "priority_perm_0": {"choice": "p2"},
                "priority_perm_1": {"choice": "p2"},
                "priority_perm_2": {"choice": "p2"},
                "is_atomic": {"noul": 0.99},
            }
        },
    )
    q = score_atomicity_and_priority_jev(
        "Fix small typo in README",
        "Acceptance criteria: fix typo and verify docs.",
        jev_fn=lambda _s, _q: real_decision_atom,
    )
    assert q.priority == "p2"
    assert q.atomicity_probability == 0.99
    assert q.is_atomic is True
    assert q.split_recommended is False

    real_decision_dup = SimpleNamespace(
        status="ok",
        answer={"answers": {"dup_42": {"noul": 0.98}}},
    )
    d = screen_duplicates_jev(
        "Fix small typo",
        "Exact duplicate body",
        [DedupCandidate(number=42, title="Fix small typo", url="", score=0.95, exact_title_match=True)],
        jev_fn=lambda _s, _q: real_decision_dup,
    )
    assert d.is_duplicate is True
    assert d.probability == 0.98


def test_gh_link_sub_issue_uses_native_add_sub_issue_not_comment() -> None:
    """gh_link_sub_issue must invoke native addSubIssue GraphQL, never gh issue comment."""
    import subprocess
    from fractalpus.board.gh_portal import gh_link_sub_issue

    dry = gh_link_sub_issue(10, 20, repo="owner/repo", dry_run=True)
    assert dry["ok"] is True
    assert dry["method"] == "native_addSubIssue"
    assert "comment" not in dry["argv"]
    assert "graphql" in dry["argv"]

    seen_argvs: list[list[str]] = []

    def fake_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
        seen_argvs.append(argv)
        if "view" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout='{"id": "I_kwDO123"}', stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout='{"data": {"addSubIssue": {}}}', stderr="")

    live = gh_link_sub_issue(10, 20, repo="owner/repo", dry_run=False, runner=fake_runner)
    assert live["ok"] is True
    assert live["method"] == "native_addSubIssue"
    assert any("graphql" in a for a in seen_argvs)
    assert not any("comment" in a for a in seen_argvs)


def test_mint_epic_aborts_on_parent_failure_and_reports_child_or_link_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Parent failure must abort without creating orphans; child/link failure must return exit 1."""
    import argparse
    import json
    from fractalpus.commands import gh_portal_cmd

    plan = {
        "schema_version": "MegaEpicPlanV1",
        "epic_title": "Test Epic",
        "epic_body": "Body",
        "labels": ["type:mega-epic"],
        "sub_issues": [
            {
                "title": "Atomic slice 1",
                "body": "Acceptance criteria: unit test passes.",
                "priority": "p2",
                "labels": ["status:ready"],
                "disjoint_files": ["a.py"],
            }
        ],
    }
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan), encoding="utf-8")

    # 1. Parent creation fails -> zero child calls
    create_calls: list[str] = []

    def fake_create_parent_fail(title: str, *_a, **_kw) -> dict:
        create_calls.append(title)
        return {"ok": False, "error": "boom"}

    monkeypatch.setattr(gh_portal_cmd, "gh_create_issue", fake_create_parent_fail)
    monkeypatch.setattr(
        gh_portal_cmd,
        "score_atomicity_and_priority_jev",
        lambda *_a, **_kw: type("Q", (), {"split_recommended": False})(),
    )
    args = argparse.Namespace(
        input=str(plan_file), repo="o/r", dry_run=False, json=True, force=False, allow_non_atomic=False
    )
    rc = gh_portal_cmd._cmd_mint_epic(args)
    assert rc == 1
    assert create_calls == ["Test Epic"]
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False

    # 2. Parent succeeds, link fails -> ok=False, exit 1
    def fake_create_ok(title: str, *_a, **_kw) -> dict:
        return {"ok": True, "number": 100 if title == "Test Epic" else 101}

    monkeypatch.setattr(gh_portal_cmd, "gh_create_issue", fake_create_ok)
    monkeypatch.setattr(gh_portal_cmd, "gh_link_sub_issue", lambda *_a, **_kw: {"ok": False, "error": "link_err"})
    rc2 = gh_portal_cmd._cmd_mint_epic(args)
    assert rc2 == 1
    out2 = json.loads(capsys.readouterr().out)
    assert out2["ok"] is False


def test_mint_epic_blocks_multi_subsystem_bloat_and_scrubs_rejected_title(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Multi-subsystem bloated sub-issues trigger atomicity_gate and scrub PII paths; 21 files alone does not."""
    import argparse
    import json
    from fractalpus.commands import gh_portal_cmd

    synthetic_home = "/ho" + "me/alice/example"
    plan = {
        "schema_version": "MegaEpicPlanV1",
        "epic_title": "Test Epic",
        "epic_body": "Body",
        "labels": ["type:mega-epic"],
        "sub_issues": [
            {
                "title": f"Fix {synthetic_home}/secret.py across auth, billing, cli, database, frontend",
                "body": "Rewrite auth, billing, cli, database, and frontend in one issue.",
                "priority": "p2",
                "labels": ["status:ready"],
                "disjoint_files": [f"file_{i}.py" for i in range(21)],
            }
        ],
    }
    plan_file = tmp_path / "plan_bloat.json"
    plan_file.write_text(json.dumps(plan), encoding="utf-8")

    args = argparse.Namespace(
        input=str(plan_file), repo="o/r", dry_run=True, json=True, force=False, allow_non_atomic=False
    )
    rc = gh_portal_cmd._cmd_mint_epic(args)
    assert rc == 2
    raw_out = capsys.readouterr().out
    assert synthetic_home not in raw_out
    data = json.loads(raw_out)
    assert data["blocked_by"] == "atomicity_gate"


def test_file_issue_does_not_bypass_dedup_on_allow_non_atomic(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--allow-non-atomic must NOT disable duplicate screening."""
    import argparse
    import json
    from fractalpus.board.gh_portal import DuplicateScreenResult
    from fractalpus.commands import gh_portal_cmd

    monkeypatch.setattr(gh_portal_cmd, "gh_list_open_issues", lambda _r: [{"number": 7, "title": "Dup"}])
    monkeypatch.setattr(
        gh_portal_cmd,
        "gh_create_issue",
        lambda *_a, **_kw: {"ok": True, "number": 999999, "dry_run": False},
    )
    monkeypatch.setattr(
        gh_portal_cmd,
        "screen_duplicates_jev",
        lambda *_a, **_kw: DuplicateScreenResult(
            is_duplicate=True,
            probability=0.95,
            best_match=None,
            candidates_screened=1,
            scores={7: 0.95},
            gear_used="S1_jev",
        ),
    )
    args = argparse.Namespace(
        title="Dup",
        body="Acceptance criteria: test",
        input=None,
        label=[],
        repo="owner/repo",
        epic=None,
        dry_run=False,
        json=True,
        force=False,
        allow_non_atomic=True,
        no_dedup=False,
        allow_duplicate=False,
    )
    rc = gh_portal_cmd._cmd_file_issue(args)
    assert rc == 2
    out = json.loads(capsys.readouterr().out)
    assert out["blocked_by"] == "dedup_gate"


def test_concurrent_no_dedup_does_not_permanently_disable_dedup_guard() -> None:
    """ContextVar-scoped --no-dedup must restore dedup guard after overlapping calls."""
    import argparse
    import threading
    gh_board = __import__("scripts.gh_board", fromlist=["gh_board"])

    calls: list[bool] = []
    barrier = threading.Barrier(2)

    def fake_base_create(args: argparse.Namespace) -> int:
        lifecycle = gh_board._CELLS_MOD.load_cell("lifecycle")
        res = lifecycle.check_duplicate_before_create("o/r", "title", "body")
        calls.append(bool(res.get("bypassed")))
        if getattr(args, "no_dedup", False):
            barrier.wait(timeout=5)
        return 0

    orig_base = gh_board._BASE_CMD_CREATE
    gh_board._BASE_CMD_CREATE = fake_base_create
    try:
        t1 = threading.Thread(target=gh_board.cmd_create, args=(argparse.Namespace(no_dedup=True, force=False),))
        t2 = threading.Thread(target=gh_board.cmd_create, args=(argparse.Namespace(no_dedup=True, force=False),))
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)
        assert calls == [True, True]
        assert gh_board._NO_DEDUP_ACTIVE.get() is False
    finally:
        gh_board._BASE_CMD_CREATE = orig_base


def test_gh_link_sub_issue_omitted_repo_resolves_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Omitting repo must pass empty string (not None) to resolve_repo and reject unverified conflicts."""
    import json
    gh_board = __import__("scripts.gh_board", fromlist=["gh_board"])
    from fractalpus.board.gh_portal import gh_link_sub_issue
    from fractalpus.board_cells import subissues

    seen_repo_args: list[Any] = []
    monkeypatch.setattr(subissues, "resolve_repo", lambda r: (seen_repo_args.append(r), "o/r")[1])
    def fake_run_gh(args: list[str], **_kw: Any) -> str:
        return json.dumps({"id": f"I_{args[2]}", "number": int(args[2])})
    monkeypatch.setattr(subissues, "run_gh", fake_run_gh)
    monkeypatch.setattr(gh_board, "run_gh", fake_run_gh)
    # Missing parent_number on already_linked must fail closed
    monkeypatch.setattr(
        subissues,
        "link_subissue",
        lambda *_a, **_kw: {"linked": True, "already_linked": True},
    )
    res_unverified = gh_link_sub_issue(1, 2, repo=None, dry_run=False)
    assert seen_repo_args == [""]
    assert res_unverified["ok"] is False

    # Mismatched parent_number must fail closed
    monkeypatch.setattr(
        subissues,
        "link_subissue",
        lambda *_a, **_kw: {"linked": True, "already_linked": True, "parent_number": 999},
    )
    res_mismatch = gh_link_sub_issue(1, 2, repo=None, dry_run=False)
    assert res_mismatch["ok"] is False

    # Verified matching parent_number succeeds
    monkeypatch.setattr(
        subissues,
        "link_subissue",
        lambda *_a, **_kw: {"linked": True, "already_linked": True, "parent_number": 1},
    )
    res_ok = gh_link_sub_issue(1, 2, repo=None, dry_run=False)
    assert res_ok["ok"] is True


def test_extract_jev_answers_supports_list_form_for_atomicity_and_dedup() -> None:
    """List-form Jev answers must unwrap cleanly for both atomicity/priority and dedup screening."""
    from fractalpus.board.gh_portal import (
        DedupCandidate,
        score_atomicity_and_priority_jev,
        screen_duplicates_jev,
    )

    list_quality_resp = {
        "answers": [
            {"id": "priority_perm_0", "probabilities": {"p0": 0.01, "p1": 0.09, "p2": 0.90}},
            {"id": "priority_perm_1", "probabilities": {"p0": 0.01, "p1": 0.09, "p2": 0.90}},
            {"id": "priority_perm_2", "probabilities": {"p0": 0.01, "p1": 0.09, "p2": 0.90}},
            {"id": "is_atomic", "noul": 0.96},
        ]
    }
    quality = score_atomicity_and_priority_jev(
        "Fix typo in README",
        "Update one word in docs.",
        jev_fn=lambda _s, _q: list_quality_resp,
    )
    assert quality.priority == "p2"
    assert quality.is_atomic is True
    assert quality.split_recommended is False

    list_dedup_resp = {
        "answers": [
            {"id": "dup_42", "noul": 0.91},
        ]
    }
    cand = DedupCandidate(
        number=42,
        title="Existing bug",
        url="https://github.com/o/r/issues/42",
        score=0.4,
        exact_title_match=False,
    )
    dedup = screen_duplicates_jev(
        "Existing bug report",
        "Same symptom",
        [cand],
        jev_fn=lambda _s, _q: list_dedup_resp,
    )
    assert dedup.gear_used == "S1_jev"
    assert dedup.is_duplicate is True
    assert dedup.scores[42] == 0.91


def test_repo_resolution_failure_blocks_live_writes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Live file-issue must fail closed with zero create calls when repo resolution fails."""
    import argparse
    import json
    from fractalpus.commands import gh_portal_cmd

    create_called = False

    def fail_create(*_a: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal create_called
        create_called = True
        return {"ok": True, "number": 1}

    from fractalpus.board_cells import _common as board_common

    def fail_resolve_repo(_r: str = "") -> str:
        raise RuntimeError("no repo")

    monkeypatch.setattr(board_common, "resolve_repo", fail_resolve_repo)
    monkeypatch.setattr(gh_portal_cmd, "gh_create_issue", fail_create)
    args = argparse.Namespace(
        title="Atomic fix",
        body="Acceptance criteria: pass",
        input=None,
        label=[],
        repo=None,
        epic=None,
        dry_run=False,
        json=True,
        force=True,
        allow_non_atomic=True,
        no_dedup=True,
        allow_duplicate=True,
    )
    rc = gh_portal_cmd._cmd_file_issue(args)
    assert rc == 1
    assert create_called is False
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["error"] == "repo_resolution_failed"


def test_url_references_do_not_trigger_file_count_bloat() -> None:
    """Distinct HTML URLs in an issue body must not count as >20 code files."""
    from fractalpus.board.gh_portal import _detect_bloat_signals

    urls = "\n".join(f"https://example.com/docs/page_{i}.html" for i in range(25))
    signals = _detect_bloat_signals("Check doc links", urls)
    assert "file_count>20" not in signals


def test_gh_board_reload_does_not_recurse() -> None:
    """Reloading scripts.gh_board must not cause RecursionError in _build_parser()."""
    import importlib
    gh_board = __import__("scripts.gh_board", fromlist=["gh_board"])

    reloaded = importlib.reload(gh_board)
    ap = reloaded._build_parser()
    assert ap is not None


def test_file_issue_epic_link_failure_returns_nonzero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """file-issue --epic must return exit 1 when linking fails."""
    import argparse
    import json
    from fractalpus.commands import gh_portal_cmd

    monkeypatch.setattr(gh_portal_cmd, "gh_create_issue", lambda *_a, **_kw: {"ok": True, "number": 55, "dry_run": False})
    monkeypatch.setattr(gh_portal_cmd, "gh_link_sub_issue", lambda *_a, **_kw: {"ok": False, "error": "gql_fail"})
    args = argparse.Namespace(
        title="Atomic fix",
        body="Acceptance criteria: pass",
        input=None,
        label=[],
        repo="o/r",
        epic=10,
        dry_run=False,
        json=True,
        force=True,
        allow_non_atomic=True,
        no_dedup=True,
        allow_duplicate=True,
    )
    rc = gh_portal_cmd._cmd_file_issue(args)
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False


def test_gh_link_sub_issue_cross_repo_parent_node_id_collision_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same parent issue number in a different repo (different node ID) must fail closed."""
    import json
    from fractalpus.board.gh_portal import gh_link_sub_issue
    from fractalpus.board_cells import subissues

    def make_conflict_gql(actual_parent_id: str) -> Any:
        def fake_gql(query: str, _variables: dict[str, Any]) -> dict[str, Any]:
            if "addSubIssue" in query:
                raise RuntimeError("Issue already has a parent")
            return {
                "data": {
                    "parentNode": {"id": "I_target_10", "number": 10},
                    "childNode": {"parent": {"id": actual_parent_id, "number": 10}},
                }
            }

        return fake_gql

    # Direct subissues.link_subissue: mismatched parent node ID with same number #10 must raise RuntimeError
    with pytest.raises(RuntimeError, match="I_other_10"):
        subissues.link_subissue(
            "I_target_10",
            "I_target_25",
            epic_number=10,
            child_number=25,
            gql=make_conflict_gql("I_other_10"),
        )

    # Direct subissues.link_subissue: matching parent node ID succeeds with already_linked=True
    ok_direct = subissues.link_subissue(
        "I_target_10",
        "I_target_25",
        epic_number=10,
        child_number=25,
        gql=make_conflict_gql("I_target_10"),
    )
    assert ok_direct == {"linked": True, "already_linked": True}

    # End-to-end gh_link_sub_issue with cross-repo node ID collision
    gh_board = __import__("scripts.gh_board", fromlist=["gh_board"])
    monkeypatch.setattr(subissues, "resolve_repo", lambda r: r or "target/repo")

    def fake_run_gh(args: list[str], **_kw: Any) -> str:
        num = int(args[2])
        return json.dumps({"id": f"I_target_{num}", "number": num})

    monkeypatch.setattr(subissues, "run_gh", fake_run_gh)
    monkeypatch.setattr(gh_board, "run_gh", fake_run_gh)
    conflict_gql = make_conflict_gql("I_other_10")
    monkeypatch.setattr(subissues, "graphql", conflict_gql)
    monkeypatch.setattr(gh_board, "graphql", conflict_gql)
    res_cross_repo = gh_link_sub_issue(10, 25, repo="target/repo", dry_run=False)
    assert res_cross_repo["ok"] is False

    # Also verify gh_link_sub_issue rejects already_linked payload with mismatched parent_id
    monkeypatch.setattr(
        subissues,
        "link_subissue",
        lambda *_a, **_kw: {
            "linked": True,
            "already_linked": True,
            "parent_number": 10,
            "parent_id": "I_other_10",
        },
    )
    res_mismatched_id = gh_link_sub_issue(10, 25, repo="target/repo", dry_run=False)
    assert res_mismatched_id["ok"] is False

    # Matching parent_id + parent_number succeeds with already_linked=True
    monkeypatch.setattr(
        subissues,
        "link_subissue",
        lambda *_a, **_kw: {
            "linked": True,
            "already_linked": True,
            "parent_number": 10,
            "parent_id": "I_target_10",
        },
    )
    res_matching = gh_link_sub_issue(10, 25, repo="target/repo", dry_run=False)
    assert res_matching["ok"] is True
    assert res_matching["result"]["already_linked"] is True


def test_board_cells_cli_plan_epic_import_order_independent() -> None:
    """python -m fractalpus.board_cells plan-epic --help must work without importing scripts.gh_board first."""
    import subprocess
    import sys
    from fractalpus.board_cells import cli as board_cli

    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.board_cells", "plan-epic", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--dry-run" in proc.stdout
    assert "--mint" in proc.stdout

    parser = board_cli._build_parser()
    parsed_plan = parser.parse_args(["plan-epic", "--dry-run", "--json"])
    assert parsed_plan.dry_run is True
    assert parsed_plan.json is True

    parsed_create = parser.parse_args(
        ["create", "--title", "Sample", "--no-dedup", "--force", "--allow-duplicate"]
    )
    assert parsed_create.no_dedup is True
    assert parsed_create.force is True
    assert parsed_create.allow_duplicate is True


def test_duplicate_rejection_redacts_secrets_in_best_match_title(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Duplicate rejection under S0_fallback must redact secrets in best_match.title."""
    import argparse
    import json
    from fractalpus.board import gh_portal
    from fractalpus.commands import gh_portal_cmd

    synthetic_token = "ghp_" + "A" * 36
    leaky_title = f"Webhook auth failure {synthetic_token} on retry"

    def jev_unavailable(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("jev unavailable")

    cand = gh_portal.DedupCandidate(
        number=77,
        title=leaky_title,
        url="https://github.com/o/r/issues/77",
        score=0.98,
        exact_title_match=True,
    )
    dedup = gh_portal.screen_duplicates_jev(
        leaky_title,
        "Same webhook retry failure",
        [cand],
        jev_fn=jev_unavailable,
    )
    assert dedup.gear_used == "S0_fallback"
    assert dedup.is_duplicate is True
    dedup_dict = dedup.to_dict()
    assert synthetic_token not in json.dumps(dedup_dict)
    assert "[REDACTED_SECRET]" in dedup_dict["best_match"]["title"]

    monkeypatch.setattr(
        gh_portal_cmd,
        "gh_list_open_issues",
        lambda *_a, **_kw: [
            {
                "number": 77,
                "title": leaky_title,
                "body": "Same webhook retry failure",
                "url": "https://github.com/o/r/issues/77",
            }
        ],
    )
    monkeypatch.setattr(
        gh_portal_cmd,
        "screen_duplicates_jev",
        lambda title, body, cands, **_kw: gh_portal.screen_duplicates_jev(
            title, body, cands, jev_fn=jev_unavailable
        ),
    )
    args = argparse.Namespace(
        title=leaky_title,
        body="Acceptance criteria: retry succeeds",
        input=None,
        label=[],
        repo="o/r",
        epic=None,
        dry_run=False,
        json=True,
        force=False,
        allow_non_atomic=True,
        no_dedup=False,
        allow_duplicate=False,
    )
    rc = gh_portal_cmd._cmd_file_issue(args)
    assert rc == 2
    raw_out = capsys.readouterr().out
    assert synthetic_token not in raw_out
    out = json.loads(raw_out)
    assert out["blocked_by"] == "dedup_gate"
    assert "[REDACTED_SECRET]" in out["dedup"]["best_match"]["title"]


def test_board_cells_plan_epic_dry_run_emits_valid_json() -> None:
    """P1 #1: python -B -m fractalpus.board_cells plan-epic --dry-run --prompt test exits 0 with JSON."""
    import json
    import subprocess
    import sys

    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.board_cells", "plan-epic", "--dry-run", "--prompt", "test"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload.get("schema_version") == "MegaEpicPlanV1"
    assert isinstance(payload.get("sub_issues"), list) and len(payload["sub_issues"]) >= 1


def test_dry_run_file_issue_and_mint_epic_skip_hosted_jev(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> None:
    """P1 #2: dry_run=True on file-issue and mint-epic must make zero hosted Jev calls."""
    import argparse
    import json
    from fractalpus.board import gh_portal
    from fractalpus.commands import gh_portal_cmd

    jev_calls: list[Any] = []

    def fail_if_called(*args: Any, **kwargs: Any) -> Any:
        jev_calls.append((args, kwargs))
        raise AssertionError("hosted Jev must NOT be called during dry_run=True")

    monkeypatch.setattr("fractalpus.jev_adapter.ask_pack", fail_if_called)

    # Direct scoring API with dry_run=True
    direct_res = gh_portal.score_atomicity_and_priority_jev(
        "Unpublished draft title",
        "unpublished notes",
        dry_run=True,
    )
    assert direct_res.gear_used == "S0_dry_run"
    assert jev_calls == []

    # file-issue --dry-run
    file_args = argparse.Namespace(
        title="Unpublished draft title",
        body="unpublished notes",
        input=None,
        label=[],
        repo="o/r",
        epic=None,
        dry_run=True,
        json=True,
        force=False,
        allow_non_atomic=False,
        no_dedup=False,
        allow_duplicate=False,
    )
    rc_file = gh_portal_cmd._cmd_file_issue(file_args)
    assert rc_file == 0
    file_out = json.loads(capsys.readouterr().out)
    assert file_out["ok"] is True
    assert file_out["quality"]["gear_used"] == "S0_dry_run"
    assert jev_calls == []

    # mint-epic --dry-run
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(
        json.dumps(
            {
                "schema_version": "MegaEpicPlanV1",
                "epic_title": "Draft epic",
                "epic_body": "unpublished notes",
                "labels": ["type:mega-epic", "level:L0", "status:ready"],
                "sub_issues": [
                    {
                        "title": "Draft sub-issue",
                        "body": "unpublished notes with acceptance criteria",
                        "labels": ["type:feature", "priority:P2", "status:ready"],
                        "priority": "p2",
                        "disjoint_files": ["foo.py"],
                        "gear_tag": "S0",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    mint_args = argparse.Namespace(
        input=str(plan_file),
        repo="o/r",
        dry_run=True,
        force=False,
        allow_non_atomic=False,
        json=True,
    )
    rc_mint = gh_portal_cmd._cmd_mint_epic(mint_args)
    assert rc_mint == 0
    mint_out = json.loads(capsys.readouterr().out)
    assert mint_out["ok"] is True
    assert jev_calls == []


def test_file_issue_preserves_redaction_receipts(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """P2: Double scrubbing must preserve initial redaction receipts in issue.redactions."""
    import argparse
    import json
    from fractalpus.commands import gh_portal_cmd

    synthetic_secret = "ghp_" + "B" * 36
    args = argparse.Namespace(
        title="Fix webhook retry",
        body=f"Observed leak {synthetic_secret} in log. Acceptance criteria: scrubbed.",
        input=None,
        label=[],
        repo="o/r",
        epic=None,
        dry_run=True,
        json=True,
        force=False,
        allow_non_atomic=False,
        no_dedup=False,
        allow_duplicate=False,
    )
    rc = gh_portal_cmd._cmd_file_issue(args)
    assert rc == 0
    raw = capsys.readouterr().out
    assert synthetic_secret not in raw
    out = json.loads(raw)
    assert out["issue"]["redactions"]
    assert "github_ghp" in out["issue"]["redactions"]


def test_score_atomicity_parses_jev_answer_and_falls_back_on_zero_probs() -> None:
    """P2: Valid Jev {'answer': 'p2'} responses produce p2, not p0; all-zero falls back locally."""
    from fractalpus.board import gh_portal

    res_answer = gh_portal.score_atomicity_and_priority_jev(
        "Routine hygiene task",
        "Acceptance criteria: lint passes.",
        jev_fn=lambda _s, _q: {
            "priority_perm_0": {"answer": "p2"},
            "priority_perm_1": {"answer": "p2"},
            "priority_perm_2": {"answer": "p2"},
            "is_atomic": 0.9,
        },
    )
    assert res_answer.priority == "p2"
    assert res_answer.priority_probabilities["p2"] == 1.0

    res_zero = gh_portal.score_atomicity_and_priority_jev(
        "Routine docs tweak",
        "Acceptance criteria: typo fixed.",
        jev_fn=lambda _s, _q: {
            "priority_perm_0": {"probabilities": {"p0": 0.0, "p1": 0.0, "p2": 0.0}},
            "priority_perm_1": {"probabilities": {"p0": 0.0, "p1": 0.0, "p2": 0.0}},
            "priority_perm_2": {"probabilities": {"p0": 0.0, "p1": 0.0, "p2": 0.0}},
            "is_atomic": 0.9,
        },
    )
    assert res_zero.priority == "p2"


def test_score_atomicity_ignores_arbitrary_prose_file_counts() -> None:
    """P2: Prose quantities like 'allow selection of up to 100 files' must not cap atomicity at 0.25."""
    from fractalpus.board import gh_portal

    res = gh_portal.score_atomicity_and_priority_jev(
        "Add file picker limit test",
        "Edit only foo.py. Add tests to allow selection of up to 100 files.",
        jev_fn=lambda _s, _q: {
            "priority_perm_0": {"answer": "p2"},
            "priority_perm_1": {"answer": "p2"},
            "priority_perm_2": {"answer": "p2"},
            "is_atomic": 0.99,
        },
    )
    assert res.atomicity_probability == 0.99
    assert res.is_atomic is True
    assert res.split_recommended is False

    # Cohesive 50-file mechanical refactor must NOT be artificially clamped to <= 0.25 (#3692).
    res_cohesive_50 = gh_portal.score_atomicity_and_priority_jev(
        "Mechanical rename across 50 files",
        "Rename legacy helper across 50 files in a single subsystem with full unit test verification.",
        disjoint_files=[f"fractalpus/mod_{i}.py" for i in range(50)],
        jev_fn=lambda _s, _q: {
            "priority_perm_0": {"answer": "p1"},
            "priority_perm_1": {"answer": "p1"},
            "priority_perm_2": {"answer": "p1"},
            "is_atomic": 0.92,
        },
    )
    assert res_cohesive_50.atomicity_probability == 0.92
    assert res_cohesive_50.is_atomic is True
    assert res_cohesive_50.split_recommended is False


def test_board_cells_create_honors_no_dedup_and_force_in_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pass-4 P1 #1: package-level cmd_create must honor --no-dedup and --force."""
    import argparse
    from fractalpus.board_cells import cli as board_cli
    from fractalpus.board_cells import lifecycle
    from fractalpus import gh_board

    seen_allow_dup: list[bool] = []

    def fake_check(*_a: Any, **kw: Any) -> dict[str, Any]:
        seen_allow_dup.append(bool(kw.get("allow_duplicate", False)))
        return {"is_duplicate": False}

    def fake_run_gh(argv: list[str], **_kw: Any) -> str:
        import json

        if "view" in argv:
            return json.dumps({"id": "I_99", "number": 99, "url": "https://github.com/o/r/issues/99"})
        return "https://github.com/o/r/issues/99"

    monkeypatch.setattr(lifecycle, "check_duplicate_before_create", fake_check)
    monkeypatch.setattr(gh_board, "check_duplicate_before_create", fake_check)
    monkeypatch.setattr(lifecycle, "run_gh", fake_run_gh)
    monkeypatch.setattr(gh_board, "run_gh", fake_run_gh)

    # --no-dedup skips duplicate checker completely
    ns_no_dedup = argparse.Namespace(
        repo="o/r", title="Sample", title_file="", body="", body_file="",
        milestone="", label=[], epic=0, dry_run=False,
        no_dedup=True, force=False, allow_duplicate=False,
    )
    assert board_cli.cmd_create(ns_no_dedup) == 0
    assert seen_allow_dup == []

    # --force invokes checker with allow_duplicate=True
    ns_force = argparse.Namespace(
        repo="o/r", title="Sample", title_file="", body="", body_file="",
        milestone="", label=[], epic=0, dry_run=False,
        no_dedup=False, force=True, allow_duplicate=False,
    )
    assert board_cli.cmd_create(ns_force) == 0
    assert seen_allow_dup == [True]


def test_plan_epic_blocks_private_capture_paths_before_planner_and_mint(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Pass-4 P1 #2: plan-epic must enforce intake_guard before planner and before mint."""
    import argparse
    import json
    import subprocess
    import sys
    from fractalpus.board import gh_portal
    from fractalpus.board_cells import cli as board_cli

    # Subprocess verification through fresh package entrypoint
    proc = subprocess.run(
        [
            sys.executable, "-B", "-m", "fractalpus.board_cells",
            "plan-epic", "--mint", "-R", "o/r",
            "--prompt", "Review .ops/captures/internal.png",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    proc_out = json.loads(proc.stdout)
    assert proc_out["blocked_by"] == "intake_guard"

    planner_calls: list[Any] = []
    create_calls: list[Any] = []

    monkeypatch.setattr(
        gh_portal,
        "plan_mega_epic",
        lambda *a, **kw: planner_calls.append((a, kw))
        or gh_portal.MegaEpicPlanV1(
            schema_version="MegaEpicPlanV1",
            epic_title="Clean epic",
            epic_body="Generated .ops/captures/leak.png",
            sub_issues=(
                gh_portal.SubIssueSpec(
                    title="Child task",
                    body="Acceptance criteria: done",
                    labels=("type:feature", "priority:P2", "status:ready"),
                    priority="p2",
                    disjoint_files=("foo.py",),
                ),
            ),
        ),
    )
    monkeypatch.setattr(
        gh_portal,
        "gh_create_issue",
        lambda *a, **kw: create_calls.append((a, kw))
        or {"ok": True, "number": 10, "url": "https://github.com/o/r/issues/10"},
    )

    ns_input = argparse.Namespace(
        prompt="Review .ops/captures/internal.png",
        input=None, repo="o/r", dry_run=False, mint=True,
        force=False, allow_non_atomic=False, json=True,
    )
    assert board_cli.cmd_plan_epic(ns_input) == 2
    out_input = json.loads(capsys.readouterr().out)
    assert out_input["blocked_by"] == "intake_guard"
    assert planner_calls == []
    assert create_calls == []

    # Clean prompt whose generated plan contains a private capture path must also block before mint.
    ns_gen = argparse.Namespace(
        prompt="Summarize benign feature work",
        input=None, repo="o/r", dry_run=False, mint=True,
        force=False, allow_non_atomic=False, json=True,
    )
    assert board_cli.cmd_plan_epic(ns_gen) == 2
    out_generated = json.loads(capsys.readouterr().out)
    assert out_generated["blocked_by"] == "intake_guard"
    assert len(planner_calls) == 1
    assert create_calls == []


def test_score_atomicity_maps_positional_probability_vectors_and_over_20_files() -> None:
    """Pass-4 P2s: positional choice vectors and 'Edit over 20 files' boundary."""
    from fractalpus.board import gh_portal

    res_vec = gh_portal.score_atomicity_and_priority_jev(
        "Docs change",
        "Acceptance criteria: updated.",
        jev_fn=lambda _s, _q: {
            "priority_perm_0": {"probabilities": [1.0, 0.0, 0.0]},
            "priority_perm_1": {"probabilities": [0.0, 0.0, 1.0]},
            "priority_perm_2": {"probabilities": [0.0, 1.0, 0.0]},
            "is_atomic": 0.9,
        },
    )
    assert res_vec.priority == "p0"
    assert res_vec.priority_probabilities["p0"] == 1.0

    res_over_20 = gh_portal.score_atomicity_and_priority_jev(
        "Large sweep",
        "Edit over 20 files in the repo.",
        jev_fn=lambda _s, _q: {
            "priority_perm_0": {"answer": "p1"},
            "priority_perm_1": {"answer": "p1"},
            "priority_perm_2": {"answer": "p1"},
            "is_atomic": 0.95,
        },
    )
    assert res_over_20.atomicity_probability == 0.95
    assert res_over_20.is_atomic is True
    assert res_over_20.split_recommended is False

