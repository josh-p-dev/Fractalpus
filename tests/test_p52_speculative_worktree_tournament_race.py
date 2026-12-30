"""Focused integration tests for P52 speculative worktree tournament race."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from fractalpus.speculative.tournament_judge import (
    judge_candidates,
    verify_receipt_hmac,
)
from fractalpus.speculative.uncertainty_gate import (
    JEV_STATUS_LIVE,
    SpeculationArmV1,
    evaluate_speculation_k,
)
from fractalpus.speculative.worktree_race import (
    SpeculativeWorktreeRace,
    verify_zero_leaked_worktrees,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _init_temp_repo(repo_root: Path) -> Path:
    repo_root.mkdir(parents=True, exist_ok=True)
    kwargs = windows_silent_subprocess_kwargs()

    for cmd in (
        ["git", "init"],
        ["git", "config", "user.name", "Fractalpus Test"],
        ["git", "config", "user.email", "test@example.com"],
    ):
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            **kwargs,
        )
        assert proc.returncode == 0, f"{cmd} failed: {proc.stderr or proc.stdout}"

    (repo_root / "calc.py").write_text(
        '"""Tiny calculator module."""\n\n\ndef add(a: int, b: int) -> int:\n    return a - b\n',
        encoding="utf-8",
    )
    (repo_root / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )

    for cmd in (
        ["git", "add", "calc.py", "test_calc.py"],
        ["git", "commit", "-m", "init"],
    ):
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            **kwargs,
        )
        assert proc.returncode == 0, f"{cmd} failed: {proc.stderr or proc.stdout}"

    return repo_root


def test_uncertainty_gate_skips_and_triggers_speculative_race() -> None:
    def low_jev_client(
        _state: dict[str, Any],
        _questions: list[dict[str, Any]],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        return {
            "status": "ok",
            "call_id": "jev-low-001",
            "answers": {
                "epistemic_uncertainty": {"score": 0.1},
                "coupling_risk": {"score": 0.1},
            },
        }

    low_plan = evaluate_speculation_k(
        "Rename a local constant in a single helper.",
        jev_client=low_jev_client,
    )
    assert low_plan.k == 1
    assert len(low_plan.diverse_arms) == 1
    assert low_plan.jev_status == JEV_STATUS_LIVE

    def high_jev_client(
        _state: dict[str, Any],
        _questions: list[dict[str, Any]],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        return {
            "status": "ok",
            "call_id": "jev-high-001",
            "answers": {
                "epistemic_uncertainty": {"score": 0.9},
                "coupling_risk": {"score": 0.8},
            },
        }

    high_plan = evaluate_speculation_k(
        "Refactor distributed scheduler state transitions across subsystems.",
        jev_client=high_jev_client,
    )
    assert high_plan.k >= 2
    assert len(high_plan.diverse_arms) == high_plan.k
    assert len({arm.model_family for arm in high_plan.diverse_arms}) == high_plan.k
    assert len({arm.prompt_strategy for arm in high_plan.diverse_arms}) == high_plan.k


def test_speculative_worktree_race_tournament_winner_and_cleanup(
    tmp_path: Path,
) -> None:
    repo_root = _init_temp_repo(tmp_path / "repo")
    arms = [
        SpeculationArmV1(
            arm_id="arm-pass",
            model_family="family-a",
            model_slug="model-a",
            prompt_strategy="direct_minimal",
            role_bias="pragmatic",
        ),
        SpeculationArmV1(
            arm_id="arm-fail",
            model_family="family-b",
            model_slug="model-b",
            prompt_strategy="adversarial_edge_first",
            role_bias="verifier",
        ),
    ]

    captured: dict[str, Any] = {}

    def executor_fn(arm: SpeculationArmV1, wt_path: Path) -> dict[str, str]:
        calc_path = wt_path / "calc.py"
        if arm.arm_id == "arm-pass":
            calc_path.write_text(
                '"""Tiny calculator module."""\n\n\ndef add(a: int, b: int) -> int:\n    return a + b\n',
                encoding="utf-8",
            )
            return {"result": "fixed"}
        calc_path.write_text(
            '"""Tiny calculator module."""\n\n\ndef add(a: int, b: int) -> int:\n    return a * b\n',
            encoding="utf-8",
        )
        return {"result": "broken"}

    def pre_cleanup_hook(outcomes: list[Any]) -> None:
        receipt = judge_candidates(
            outcomes,
            test_targets=["test_calc.py"],
            run_pytest=True,
            run_ruff=True,
            run_airlock=True,
            enable_adversarial_judge=False,
        )
        captured["receipt"] = receipt

    with SpeculativeWorktreeRace(
        repo_root,
        arms,
        worktree_base=tmp_path / "wts",
        run_id="p52-test",
    ) as race:
        race.run(executor_fn, pre_cleanup_hook=pre_cleanup_hook)

    receipt = captured["receipt"]
    assert receipt.winner_arm_id == "arm-pass"
    eliminated_ids = [entry["arm_id"] for entry in receipt.eliminated_arms]
    assert "arm-fail" in eliminated_ids
    assert verify_receipt_hmac(receipt) is True

    leak_report = verify_zero_leaked_worktrees(repo_root)
    assert leak_report["clean"] is True


def test_speculative_cli_status_dispatch(tmp_path: Path) -> None:
    repo_root = _init_temp_repo(tmp_path / "cli_repo")
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "speculative",
            "status",
            "--repo-root",
            str(repo_root),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"CLI failed: {proc.stderr or proc.stdout}"
    payload = json.loads(proc.stdout)
    assert isinstance(payload, dict)
    assert "worktrees" in payload
    assert payload["worktrees"].get("clean") is True
    assert "system_pressure" in payload
    assert "lessons" in payload
    assert "receipts" in payload
