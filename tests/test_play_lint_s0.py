"""Behavioral and parity tests for Pure-Blood S0 play_lint_s0 and its Python bridge."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.autopilot.multi_repo_playbooks import run_repo_playbooks
from fractalpus.autopilot.native_play_lint_bridge import (
    _lint_playbook_python,
    lint_playbook,
    resolve_play_lint_s0_binary,
    self_test,
)
from fractalpus.autopilot.native_play_lint_bridge import main as bridge_main


def _valid_playbook() -> dict[str, object]:
    return {
        "name": "nightly_heal",
        "version": "1.0",
        "repos": ["org/repo-a"],
        "steps": [
            {
                "id": "triage",
                "playbook": "pr_triage",
                "repo": "org/repo-a",
                "branch": "main",
                "gate": "ci_green",
                "depends_on": [],
            },
            {
                "id": "recover",
                "playbook": "ci_recovery",
                "repo": "org/repo-a",
                "branch": "main",
                "gate": "tests_pass",
                "depends_on": ["triage"],
            },
        ],
    }


def test_valid_playbook_passes() -> None:
    res = lint_playbook(_valid_playbook())
    assert res["ok"] is True
    assert res["valid"] is True
    assert res["errors"] == []
    assert res["step_count"] == 2


def test_missing_required_fields_rejected() -> None:
    res = _lint_playbook_python({"name": "", "repos": [], "steps": []})
    assert res["ok"] is True
    assert res["valid"] is False
    assert any("missing playbook name" in e for e in res["errors"])
    assert any("at least one step" in e for e in res["errors"])


def test_duplicate_step_ids_and_invalid_refs_rejected() -> None:
    pb = {
        "name": "dup_test",
        "repos": ["org/repo-a"],
        "steps": [
            {
                "id": "s1",
                "playbook": "bogus_kind",
                "repo": "org/other",
                "branch": "bad branch",
                "gate": "bad gate",
                "depends_on": ["missing_step"],
            },
            {
                "id": "s1",
                "playbook": "pr_triage",
                "repo": "org/repo-a",
                "branch": "main",
                "gate": "",
                "depends_on": [],
            },
        ],
    }
    res = _lint_playbook_python(pb)
    assert res["valid"] is False
    errs = " | ".join(res["errors"])
    assert "duplicate step id: s1" in errs
    assert "unknown playbook kind" in errs
    assert "undeclared repo" in errs
    assert "invalid branch" in errs
    assert "invalid gate" in errs
    assert "unknown dependency" in errs


def test_cyclic_dependency_rejected() -> None:
    pb = {
        "name": "cycle_test",
        "repos": ["org/repo-a"],
        "steps": [
            {"id": "a", "playbook": "pr_triage", "repo": "org/repo-a", "depends_on": ["b"]},
            {"id": "b", "playbook": "ci_recovery", "repo": "org/repo-a", "depends_on": ["a"]},
        ],
    }
    res = _lint_playbook_python(pb)
    assert res["valid"] is False
    assert any("cyclic dependency" in e for e in res["errors"])


def test_native_and_python_parity_when_binary_available() -> None:
    pb = _valid_playbook()
    py_res = _lint_playbook_python(pb)
    binary = resolve_play_lint_s0_binary()
    if binary is None:
        fallback = lint_playbook(pb)
        assert fallback["valid"] == py_res["valid"]
        assert fallback["step_count"] == py_res["step_count"]
    else:
        native_res = lint_playbook(pb, binary_path=binary)
        assert native_res["ok"] == py_res["ok"]
        assert native_res["valid"] == py_res["valid"]
        assert native_res["step_count"] == py_res["step_count"]
        assert native_res["errors"] == py_res["errors"]


def test_cli_entrypoint_and_malformed_input(tmp_path: Path, capsys) -> None:
    assert bridge_main(["--self-test"]) == 0
    out = json.loads(capsys.readouterr().out.strip())
    assert out["ok"] is True
    assert out["engine"] == "play_lint_s0"

    empty_file = tmp_path / "empty.json"
    empty_file.write_text("", encoding="utf-8")
    assert bridge_main(["--input", str(empty_file)]) == 1
    assert json.loads(capsys.readouterr().out.strip())["error_code"] == "EMPTY_INPUT"

    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{not-json", encoding="utf-8")
    assert bridge_main(["--input", str(bad_file)]) == 1
    assert json.loads(capsys.readouterr().out.strip())["error_code"] == "INVALID_JSON"

    valid_file = tmp_path / "valid.json"
    valid_file.write_text(json.dumps(_valid_playbook()), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.autopilot.native_play_lint_bridge", "--input", str(valid_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert json.loads(proc.stdout.strip())["valid"] is True


def test_live_caller_run_repo_playbooks_rejects_invalid_spec(tmp_path: Path) -> None:
    receipt = run_repo_playbooks(
        tmp_path,
        playbooks=("stale_lock_healing",),
        dry_run=True,
        context={"playbook_spec": {"name": "", "steps": []}},
    )
    assert receipt["ok"] is False
    assert "playbook_spec" in receipt["errors"]
    assert receipt["playbook_lint"]["valid"] is False
    assert self_test()["ok"] is True
