"""Exercise JIT replay from outside the observed repository."""

import json
from pathlib import Path

import pytest

from fractalpus.smartscripts.autonomic_jit_distiller import process_post_tool_use
from fractalpus.smartscripts.healer import SelfHealingEngine
from fractalpus.smartscripts.runtime import SmartScriptRuntime


def _compile(root: Path, first: str = "python location.py") -> tuple[SmartScriptRuntime, str]:
    for command in (first, "python --version") * 2:
        result = process_post_tool_use(
            {"tool_name": "bash", "tool_input": {"command": command}, "tool_response": {"exit_code": 0}},
            repo_root=root,
        )
    assert result["status"] == "compiled"
    return SmartScriptRuntime(result["store_dir"]), result["skill_id"]


def _states(runtime: SmartScriptRuntime, skill_id: str) -> list[str]:
    events = map(json.loads, runtime.ledger_path.read_text(encoding="utf-8").splitlines())
    return [event["state"] for event in events if event["capability_id"] == skill_id]


@pytest.mark.parametrize("explicit_root", [False, True])
def test_jit_shell_runs_in_repository_and_only_live_work_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit_root: bool
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "location.py").write_text("import os\nprint(os.getcwd())\n", encoding="utf-8")
    runtime, skill_id = _compile(repo)
    monkeypatch.chdir(tmp_path)
    assert runtime.run(skill_id, {}, dry_run=True).success
    synthetic = runtime.run(skill_id, {}, provenance="synthetic_test", require_live_provenance=False)
    assert synthetic.fallback_reason == "synthetic_provenance_rejected"
    assert runtime.run(skill_id, {"jit_ready": False}).fallback_reason == "precondition_failed"
    assert _states(runtime, skill_id) == ["available", "enabled"]

    receipt = runtime.run(skill_id, {}, repo_root=repo if explicit_root else None)
    assert receipt.success, receipt.error_details
    assert Path(receipt.step_outputs[0]["stdout"].strip()).samefile(repo)
    assert _states(runtime, skill_id) == ["available", "enabled", "invoked", "executed", "effective"]

    (repo / "location.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
    failed = runtime.run(skill_id, {})
    assert not failed.success
    assert failed.step_outputs[0]["exit_code"] == 1
    assert _states(runtime, skill_id)[4:] == ["effective", "invoked"]


def test_jit_missing_executable_does_not_count_as_invoked(tmp_path: Path) -> None:
    runtime, skill_id = _compile(tmp_path, "r47-missing-executable-2492 --version")
    receipt = runtime.run(skill_id, {})
    assert not receipt.success
    assert receipt.step_outputs[0]["error_message"].startswith("OSError:")
    assert _states(runtime, skill_id) == ["available", "enabled"]


def test_jit_rechecks_repaired_arguments_before_replaying_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "location.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        "if '--old' in sys.argv: raise SystemExit('unknown option --old')\n"
        "print(Path.cwd())\n",
        encoding="utf-8",
    )
    runtime, skill_id = _compile(repo, "python location.py --old")
    monkeypatch.chdir(tmp_path)
    runtime.healer = SelfHealingEngine(flag_hints={"--old": "--output=../escape"})
    rejected = runtime.run(skill_id, {}, auto_heal=True)
    assert not rejected.success
    assert _states(runtime, skill_id) == ["available", "enabled", "invoked"]

    runtime.healer = SelfHealingEngine(flag_hints={"--old": "--new"})
    repaired = runtime.run(skill_id, {}, auto_heal=True)
    assert repaired.success and repaired.healed, repaired.error_details
    assert Path(repaired.step_outputs[0]["stdout"].strip()).samefile(repo)
    assert _states(runtime, skill_id)[-3:] == ["invoked", "executed", "effective"]
    events = [json.loads(line) for line in runtime.ledger_path.read_text(encoding="utf-8").splitlines()]
    assert {row["execution_id"] for row in events[-3:]} == {repaired.execution_id}
    assert events[-1]["detail"]["receipt_id"] == repaired.receipt_id
