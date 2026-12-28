"""Behavioral tests for speculative uncertainty gate and isolated git worktree race."""

from __future__ import annotations

from pathlib import Path
import subprocess
from typing import Any

import pytest

from fractalpus.jev_adapter import is_configured as jev_is_configured
from fractalpus.speculative import (
    CandidateOutcome,
    SpeculationArmV1,
    SpeculationPlanV1,
    SpeculativeWorktreeRace,
    evaluate_speculation_k,
    verify_zero_leaked_worktrees,
)
from fractalpus.speculative.worktree_race import read_system_pressure


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_temp_repo(tmp_path: Path) -> Path:
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    _run_git(repo_root, "init")
    _run_git(repo_root, "config", "user.email", "spec-test@fractalpus.local")
    _run_git(repo_root, "config", "user.name", "Spec Test")
    (repo_root / "app.py").write_text(
        "def greet(name: str) -> str:\n    return f'hello {name}'\n",
        encoding="utf-8",
    )
    _run_git(repo_root, "add", "app.py")
    _run_git(repo_root, "commit", "-m", "initial commit")
    return repo_root


def _make_arms(k: int) -> list[SpeculationArmV1]:
    catalog = [
        SpeculationArmV1(
            arm_id="arm-gemini",
            model_family="gemini",
            model_slug="gemini-test",
            prompt_strategy="direct_minimal",
            role_bias="minimal_diff",
        ),
        SpeculationArmV1(
            arm_id="arm-deepseek",
            model_family="deepseek",
            model_slug="deepseek-test",
            prompt_strategy="first_principles_refactor",
            role_bias="clean_architecture",
        ),
        SpeculationArmV1(
            arm_id="arm-codex",
            model_family="codex",
            model_slug="codex-test",
            prompt_strategy="adversarial_edge_first",
            role_bias="edge_case_guard",
        ),
    ]
    return catalog[:k]


def _make_jev_stub(
    *,
    uncertainty: float,
    coupling: float,
    call_id: str = "jev-stub-call-001",
):
    """Build a deterministic stub matching ask_pack(state, questions, **kwargs)."""

    def _stub(
        state: Any,
        questions: list[dict[str, Any]],
        **kwargs: Any,
    ) -> dict[str, Any]:
        answers: dict[str, Any] = {}
        for q in questions:
            qid = str(q.get("id", ""))
            qtype = str(q.get("type", "score")).lower()
            ql = qid.lower()
            if "uncert" in ql or "ambigu" in ql or "epistem" in ql:
                val = uncertainty
            elif "coupl" in ql or "risk" in ql or "cross" in ql or "blast" in ql:
                val = coupling
            else:
                val = max(uncertainty, coupling)
            if qtype == "score":
                answers[qid] = {"score": val, "value": val}
            elif qtype == "noul":
                answers[qid] = {"value": val >= 0.5, "prob": val}
            else:
                answers[qid] = {"choice": "elevated" if val >= 0.5 else "low", "value": val}
        return {
            "status": "ok",
            "call_id": call_id,
            "answers": answers,
            "raw_answers": answers,
        }

    return _stub


@pytest.mark.parametrize("k", [2, 3])
def test_real_git_worktree_race_and_winner_apply(tmp_path: Path, k: int) -> None:
    repo_root = _init_temp_repo(tmp_path)
    wt_base = tmp_path / "wt"
    arms = _make_arms(k)

    def _executor(arm: SpeculationArmV1, wt_path: Path) -> None:
        app_py = wt_path / "app.py"
        if arm.arm_id == "arm-gemini":
            app_py.write_text(
                "def greet(name: str) -> str:\n"
                "    return f'hi {name.strip()}'\n",
                encoding="utf-8",
            )
            (wt_path / "helper.py").write_text(
                "def normalize(text: str) -> str:\n    return text.strip()\n",
                encoding="utf-8",
            )
        elif arm.arm_id == "arm-deepseek":
            app_py.write_text(
                "def greet(name: str) -> str:\n"
                "    clean = name.strip()\n"
                "    return f'welcome {clean}'\n"
                "\n"
                "def farewell(name: str) -> str:\n"
                "    return f'bye {name.strip()}'\n",
                encoding="utf-8",
            )
            (wt_path / "helper_deepseek.py").write_text(
                "VERSION = '2'\n",
                encoding="utf-8",
            )
        else:
            app_py.write_text(
                "def greet(name: str) -> str:\n"
                "    if not name:\n"
                "        return 'greetings stranger'\n"
                "    return f'greetings {name}'\n",
                encoding="utf-8",
            )
            (wt_path / "helper_codex.py").write_text(
                "DEFAULT_NAME = 'stranger'\n",
                encoding="utf-8",
            )

    with SpeculativeWorktreeRace(
        repo_root,
        arms,
        worktree_base=wt_base,
        run_id=f"testk{k}",
    ) as race:
        outcomes = race.run(_executor)
        assert len(outcomes) == k
        assert all(isinstance(o, CandidateOutcome) for o in outcomes)
        assert all(o.status == "completed" for o in outcomes)

        patches = set()
        for o in outcomes:
            assert "app.py" in o.files_changed
            assert len(o.files_changed) == 2
            assert o.insertions > 0
            assert o.deletions > 0
            assert o.net_loc_delta == o.insertions - o.deletions
            assert o.latency_ms >= 0.0
            assert o.diff_patch.strip()
            patches.add(o.diff_patch)
        assert len(patches) == k

        patch_file = tmp_path / f"winner_k{k}.patch"
        exported = race.export_winner_patch("arm-gemini", output_path=patch_file)
        assert patch_file.is_file()
        assert patch_file.read_text(encoding="utf-8", newline="") == exported
        assert "helper.py" in exported

        applied = race.apply_winner_patch("arm-gemini")
        assert applied is True

    # Modified tracked file AND newly added untracked file both landed cleanly.
    assert "hi {name.strip()}" in (repo_root / "app.py").read_text(encoding="utf-8")
    assert (repo_root / "helper.py").is_file()
    assert "def normalize" in (repo_root / "helper.py").read_text(encoding="utf-8")

    leak_report = verify_zero_leaked_worktrees(repo_root)
    assert leak_report["clean"] is True
    assert leak_report["leaked_worktrees"] == []
    assert leak_report["leaked_branches"] == []


def test_pre_cleanup_hook_sees_live_worktrees_then_cleans_up(tmp_path: Path) -> None:
    repo_root = _init_temp_repo(tmp_path)
    wt_base = tmp_path / "wt"
    arms = _make_arms(2)
    observed_paths: list[Path] = []
    observed_live_flags: list[bool] = []

    def _executor(arm: SpeculationArmV1, wt_path: Path) -> None:
        (wt_path / f"{arm.arm_id}.txt").write_text("live\n", encoding="utf-8")

    def _hook(outcomes: list[CandidateOutcome]) -> None:
        for o in outcomes:
            p = Path(o.worktree_path)
            observed_paths.append(p)
            observed_live_flags.append(p.is_dir() and (p / f"{o.arm_id}.txt").is_file())

    with SpeculativeWorktreeRace(
        repo_root,
        arms,
        worktree_base=wt_base,
        run_id="hooklife",
    ) as race:
        race.run(_executor, pre_cleanup_hook=_hook)

    assert len(observed_paths) == 2
    assert all(observed_live_flags), "Worktrees must still be live during pre_cleanup_hook"
    assert all(not p.exists() for p in observed_paths), "Worktrees must be removed after __exit__"

    leak_report = verify_zero_leaked_worktrees(repo_root)
    assert leak_report["clean"] is True
    assert leak_report["leaked_worktrees"] == []
    assert leak_report["leaked_branches"] == []


def test_exception_in_executor_and_pre_cleanup_hook_leaves_zero_leaks(
    tmp_path: Path,
) -> None:
    repo_root = _init_temp_repo(tmp_path)
    wt_base = tmp_path / "wt"
    arms = _make_arms(2)

    # Case 1: executor_fn raises mid-race -> recorded as status="error", zero leaks.
    def _failing_executor(arm: SpeculationArmV1, wt_path: Path) -> None:
        if arm.arm_id == "arm-deepseek":
            raise RuntimeError("boom in deepseek arm")
        (wt_path / "ok.txt").write_text("survived\n", encoding="utf-8")

    with SpeculativeWorktreeRace(
        repo_root,
        arms,
        worktree_base=wt_base,
        run_id="execerr",
    ) as race:
        outcomes = race.run(_failing_executor)

    by_id = {o.arm_id: o for o in outcomes}
    assert by_id["arm-gemini"].status == "completed"
    assert by_id["arm-deepseek"].status == "error"
    assert by_id["arm-deepseek"].error is not None
    assert "RuntimeError" in by_id["arm-deepseek"].error
    assert verify_zero_leaked_worktrees(repo_root)["clean"] is True

    # Case 2: pre_cleanup_hook raises unhandled exception -> still zero leaks.
    def _exploding_hook(_outcomes: list[CandidateOutcome]) -> None:
        raise ValueError("judge crashed")

    with pytest.raises(ValueError, match="judge crashed"):
        with SpeculativeWorktreeRace(
            repo_root,
            arms,
            worktree_base=wt_base,
            run_id="hookerr",
        ) as race:
            race.run(
                lambda arm, wt: (wt / "work.txt").write_text(arm.arm_id, encoding="utf-8"),
                pre_cleanup_hook=_exploding_hook,
            )

    leak_report = verify_zero_leaked_worktrees(repo_root)
    assert leak_report["clean"] is True
    assert leak_report["leaked_worktrees"] == []
    assert leak_report["leaked_branches"] == []


def test_read_system_pressure_returns_real_sane_telemetry() -> None:
    telemetry = read_system_pressure()
    assert isinstance(telemetry, dict)
    assert "free_ram_mb" in telemetry
    assert "cpu_pct" in telemetry
    assert "source" in telemetry
    if telemetry["free_ram_mb"] is not None:
        assert telemetry["free_ram_mb"] > 0
    if telemetry["cpu_pct"] is not None:
        assert 0.0 <= telemetry["cpu_pct"] <= 100.0
    assert isinstance(telemetry["source"], str) and telemetry["source"].strip()


def test_evaluate_speculation_k_offline_degrades_honestly() -> None:
    def _offline_jev(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("hosted jev unreachable")

    plan = evaluate_speculation_k(
        {"task": "refactor router", "subsystems": ["routing", "scheduler"]},
        jev_client=_offline_jev,
    )
    assert isinstance(plan, SpeculationPlanV1)
    assert plan.k == 1
    assert len(plan.diverse_arms) == 1
    assert plan.jev_status == "INTELLIGENCE_UNAVAILABLE"
    assert plan.jev_call_id is None
    assert plan.epistemic_uncertainty is None
    assert plan.coupling_risk is None
    assert plan.degraded_reason is not None and "RuntimeError" in plan.degraded_reason


def test_evaluate_speculation_k_stubbed_tiers_and_no_file_count_heuristic() -> None:
    # Low uncertainty + low coupling -> k=1 even with 500 filenames attached.
    low_plan = evaluate_speculation_k(
        {
            "task": "rename helper parameter across codebase",
            "files": [f"src/mod_{i}.py" for i in range(500)],
        },
        failure_streak=0,
        jev_client=_make_jev_stub(uncertainty=0.1, coupling=0.15, call_id="jev-low-001"),
    )
    assert low_plan.k == 1
    assert low_plan.jev_status == "LIVE_JEV"
    assert low_plan.jev_call_id == "jev-low-001"
    assert len(low_plan.diverse_arms) == 1

    # Elevated uncertainty / coupling -> k=2 with cross-family + orthogonal strategy diversity.
    mid_plan = evaluate_speculation_k(
        {
            "task": "fix flaky lock ordering between cache and worker queue",
            "subsystems": ["cache", "queue"],
        },
        failure_streak=1,
        jev_client=_make_jev_stub(uncertainty=0.62, coupling=0.58, call_id="jev-mid-002"),
    )
    assert mid_plan.k == 2
    assert mid_plan.jev_status == "LIVE_JEV"
    assert mid_plan.jev_call_id == "jev-mid-002"
    assert len(mid_plan.diverse_arms) == 2
    assert len({a.model_family for a in mid_plan.diverse_arms}) == 2
    assert len({a.prompt_strategy for a in mid_plan.diverse_arms}) == 2

    # High epistemic uncertainty + high coupling + repeated failures -> k=3 with full diversity.
    high_plan = evaluate_speculation_k(
        {
            "task": "redesign distributed lease recovery across scheduler, bus, and state db",
            "subsystems": ["scheduler", "bus", "state_db", "recovery"],
        },
        failure_streak=3,
        previous_errors=["TimeoutError: lease expired", "AssertionError: split brain"],
        jev_client=_make_jev_stub(uncertainty=0.92, coupling=0.90, call_id="jev-high-003"),
    )
    assert high_plan.k == 3
    assert high_plan.jev_status == "LIVE_JEV"
    assert high_plan.jev_call_id == "jev-high-003"
    assert len(high_plan.diverse_arms) == 3
    assert len({a.model_family for a in high_plan.diverse_arms}) == 3
    assert len({a.prompt_strategy for a in high_plan.diverse_arms}) == 3


@pytest.mark.skipif(
    not jev_is_configured(),
    reason="Hosted jev-1.16.0 credentials not configured in this environment",
)
def test_evaluate_speculation_k_live_jev_smoke() -> None:
    plan = evaluate_speculation_k(
        {
            "task": "add unit test for pure helper function formatting timestamps",
            "subsystems": ["utils"],
        }
    )
    assert isinstance(plan, SpeculationPlanV1)
    assert plan.k in {1, 2, 3}
    assert plan.jev_status == "LIVE_JEV"
    assert isinstance(plan.jev_call_id, str) and plan.jev_call_id.strip()
