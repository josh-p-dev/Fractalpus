"""Tests for the fail-closed clean-room acceptance release gate."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.release_train import (
    REASON_CLEAN_ROOM_FAILED,
    CleanRoomGateResult,
    ReleaseTrainPolicy,
    plan_release,
    run_clean_room_gate,
    run_release,
)
from fractalpus.release_train.ci_gate import CIStatus


def _make_repo_with_script(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "clean_room_acceptance.py").write_text("# stub\n", encoding="utf-8")
    return repo


def _extract_out_path(cmd: list[str]) -> Path:
    idx = cmd.index("--out")
    return Path(cmd[idx + 1])


def _init_git_repo_with_commit(tmp_path: Path) -> Path:
    repo = _make_repo_with_script(tmp_path)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: initial release commit"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return repo


def test_clean_room_gate_missing_script_fails_closed(tmp_path: Path) -> None:
    res = run_clean_room_gate(tmp_path)
    assert isinstance(res, CleanRoomGateResult)
    assert res.ok is False
    assert res.reason == "missing_clean_room_script"
    assert res.returncode == 127


def test_clean_room_gate_nonzero_exit_fails_closed(tmp_path: Path) -> None:
    repo = _make_repo_with_script(tmp_path)

    def runner(cmd: list[str], cwd: Path, timeout: int) -> SimpleNamespace:
        out_path = _extract_out_path(cmd)
        out_path.write_text(json.dumps({"ok": True}), encoding="utf-8")
        return SimpleNamespace(returncode=2, stdout="", stderr="boom")

    res = run_clean_room_gate(repo, runner=runner)
    assert res.ok is False
    assert res.reason == "clean_room_nonzero_exit"
    assert res.returncode == 2
    assert res.receipt == {"ok": True}


@pytest.mark.parametrize(
    "payload",
    [
        {"ok": False},
        {"passed": False},
        {"overall_pass": False},
        {"gate_passed": False},
        {"status": "fail"},
    ],
)
def test_clean_room_gate_failing_receipt_fails_closed(
    tmp_path: Path, payload: dict[str, object]
) -> None:
    repo = _make_repo_with_script(tmp_path)

    def runner(cmd: list[str]) -> SimpleNamespace:
        out_path = _extract_out_path(cmd)
        out_path.write_text(json.dumps(payload), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    res = run_clean_room_gate(repo, runner=runner)
    assert res.ok is False
    assert res.reason == "clean_room_receipt_failed"


def test_clean_room_gate_missing_receipt_fails_closed(tmp_path: Path) -> None:
    repo = _make_repo_with_script(tmp_path)

    def runner(cmd: list[str]) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    res = run_clean_room_gate(repo, runner=runner)
    assert res.ok is False
    assert res.reason == "clean_room_missing_receipt"


def test_clean_room_gate_invalid_receipt_fails_closed(tmp_path: Path) -> None:
    repo = _make_repo_with_script(tmp_path)

    def runner(cmd: list[str]) -> SimpleNamespace:
        out_path = _extract_out_path(cmd)
        out_path.write_text("{not-json", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    res = run_clean_room_gate(repo, runner=runner)
    assert res.ok is False
    assert res.reason == "clean_room_invalid_receipt"


def test_clean_room_gate_runner_exception_fails_closed(tmp_path: Path) -> None:
    repo = _make_repo_with_script(tmp_path)

    def runner(cmd: list[str]) -> SimpleNamespace:
        raise RuntimeError("runner crashed")

    res = run_clean_room_gate(repo, runner=runner)
    assert res.ok is False
    assert res.reason == "clean_room_runner_exception"
    assert res.returncode == -1


@pytest.mark.parametrize(
    "payload",
    [
        {"ok": True},
        {"overall_pass": True, "gate_passed": True, "status": "passed"},
    ],
)
def test_clean_room_gate_passes_on_valid_receipt(
    tmp_path: Path, payload: dict[str, object]
) -> None:
    repo = _make_repo_with_script(tmp_path)

    def runner(cmd: list[str]) -> SimpleNamespace:
        out_path = _extract_out_path(cmd)
        out_path.write_text(json.dumps(payload), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="passed", stderr="")

    res = run_clean_room_gate(repo, runner=runner)
    assert res.ok is True
    assert res.reason == "passed"
    assert res.receipt == payload


def _green_ci_provider(_repo_root: Path, head_sha: str) -> CIStatus:
    return CIStatus(
        green=True,
        state="success",
        head_sha=head_sha,
        detail="all green",
        source="test",
    )


def test_plan_and_run_release_fail_closed_when_clean_room_fails(tmp_path: Path) -> None:
    repo = _init_git_repo_with_commit(tmp_path)
    policy = ReleaseTrainPolicy(
        enabled=True,
        branch="main",
        min_commits=1,
        require_ci_green=True,
        require_parity=False,
        require_behavioral_delta_gate=False,
        require_monotonic_ratchet_gate=False,
    )

    def failing_runner(cmd: list[str]) -> SimpleNamespace:
        out_path = _extract_out_path(cmd)
        out_path.write_text(json.dumps({"ok": False}), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    plan = plan_release(
        repo,
        policy=policy,
        ci_provider=_green_ci_provider,
        run_parity=False,
        run_monotonic_ratchet=False,
        run_clean_room=True,
        clean_room_runner=failing_runner,
    )
    assert plan["ready"] is False
    assert plan["reason"] == REASON_CLEAN_ROOM_FAILED
    assert plan["clean_room"]["ok"] is False

    res = run_release(
        repo,
        execute=True,
        policy=policy,
        ci_provider=_green_ci_provider,
        run_parity=False,
        run_behavioral_delta=False,
        clean_room_runner=failing_runner,
        run_post_cut_verify=False,
    )
    assert res["ready"] is False
    assert res["reason"] == REASON_CLEAN_ROOM_FAILED
    assert res["tag_created"] is False


def test_plan_and_run_release_succeed_when_clean_room_passes(tmp_path: Path) -> None:
    repo = _init_git_repo_with_commit(tmp_path)
    policy = ReleaseTrainPolicy(
        enabled=True,
        branch="main",
        min_commits=1,
        require_ci_green=True,
        require_parity=False,
        require_behavioral_delta_gate=False,
        require_monotonic_ratchet_gate=False,
    )

    def passing_runner(cmd: list[str]) -> SimpleNamespace:
        out_path = _extract_out_path(cmd)
        out_path.write_text(json.dumps({"ok": True, "overall_pass": True}), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    plan = plan_release(
        repo,
        policy=policy,
        ci_provider=_green_ci_provider,
        run_parity=False,
        run_monotonic_ratchet=False,
        run_clean_room=True,
        clean_room_runner=passing_runner,
    )
    assert plan["ready"] is True
    assert plan["clean_room"]["ok"] is True

    res = run_release(
        repo,
        execute=True,
        policy=policy,
        ci_provider=_green_ci_provider,
        run_parity=False,
        run_behavioral_delta=False,
        clean_room_runner=passing_runner,
        run_post_cut_verify=False,
    )
    assert res["ready"] is True
    assert res["tag_created"] is True
    assert res["clean_room"]["ok"] is True


def test_eval_release_pipeline_has_no_frontier_arena_v2_references() -> None:
    pipeline_path = (
        Path(__file__).resolve().parent.parent
        / "fractalpus"
        / "octopus_mesh"
        / "eval_release_pipeline.py"
    )
    text = pipeline_path.read_text(encoding="utf-8")
    assert "frontier_arena_v2" not in text


def test_commands_release_train_plan_exposes_clean_room_field(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.commands import dispatch_passthrough

    repo = _init_git_repo_with_commit(tmp_path)
    rc = dispatch_passthrough(
        "release-train",
        ["plan", "--repo-root", str(repo), "--branch", "main", "--json"],
    )
    assert rc == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["branch"] == "main"
    assert payload["unreleased_commit_count"] == 1
    assert "clean_room" in payload
    assert isinstance(payload["ready"], bool)
