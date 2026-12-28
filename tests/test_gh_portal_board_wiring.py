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
                opts = tuple(q["options"])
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
    assert {"auth", "billing", "cli", "database", "frontend", "file_count>20"}.issubset(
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
