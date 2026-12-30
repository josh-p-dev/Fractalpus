"""Behavioral tests for Pure-Blood S0 SmartScript v2 runner, Python bridge, and CLI."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

import fractalpus.commands
from fractalpus.cli import build_parser
from fractalpus.cli import main as cli_main
from fractalpus.commands.smartscript_native_cmd import COMMAND_SPEC
from fractalpus.smartscripts.blood_runner_bridge import (
    SCHEMA_VERSION,
    benchmark_native_vs_python,
    build_sample_dag,
    compute_os_headroom_parallelism,
    resolve_smartscript_runner_binary,
    run_smartscript_dag,
    validate_smartscript_dag,
)


def _diamond_dag() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": "diamond-parallel-test",
        "steps": [
            {
                "id": "fetch",
                "kind": "pure_transform",
                "depends_on": [],
                "command": "",
                "payload": "root-data",
            },
            {
                "id": "lint_branch",
                "kind": "echo",
                "depends_on": ["fetch"],
                "command": "",
                "payload": "lint-ok",
            },
            {
                "id": "type_branch",
                "kind": "echo",
                "depends_on": ["fetch"],
                "command": "",
                "payload": "types-ok",
            },
            {
                "id": "merge_gate",
                "kind": "noop",
                "depends_on": ["lint_branch", "type_branch"],
                "command": "",
                "payload": "",
            },
        ],
    }


def test_valid_dag_topological_waves_python_fallback() -> None:
    dag = _diamond_dag()
    res = validate_smartscript_dag(dag, force_python=True)

    assert res["ok"] is True
    assert res["backend"] == "python_fallback"
    assert res["schema_version"] == SCHEMA_VERSION
    assert res["workflow_id"] == "diamond-parallel-test"
    assert res["execution_order"] == ["fetch", "lint_branch", "type_branch", "merge_gate"]
    assert res["waves"] == [["fetch"], ["lint_branch", "type_branch"], ["merge_gate"]]
    assert res["error"] == ""
    assert res["error_code"] == ""


def test_cycle_missing_dep_and_duplicate_id_rejected() -> None:
    cycle_dag = {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": "cycle-wf",
        "steps": [
            {"id": "a", "kind": "noop", "depends_on": ["b"], "command": "", "payload": ""},
            {"id": "b", "kind": "noop", "depends_on": ["a"], "command": "", "payload": ""},
        ],
    }
    cycle_res = validate_smartscript_dag(cycle_dag, force_python=True)
    assert cycle_res["ok"] is False
    assert cycle_res["error_code"] == "CYCLE_DETECTED"

    missing_dep_dag = {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": "missing-dep-wf",
        "steps": [
            {"id": "a", "kind": "noop", "depends_on": ["ghost"], "command": "", "payload": ""},
        ],
    }
    missing_res = validate_smartscript_dag(missing_dep_dag, force_python=True)
    assert missing_res["ok"] is False
    assert missing_res["error_code"] == "MISSING_DEPENDENCY"

    dup_dag = {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": "dup-wf",
        "steps": [
            {"id": "dup", "kind": "noop", "depends_on": [], "command": "", "payload": ""},
            {"id": "dup", "kind": "noop", "depends_on": [], "command": "", "payload": ""},
        ],
    }
    dup_res = validate_smartscript_dag(dup_dag, force_python=True)
    assert dup_res["ok"] is False
    assert dup_res["error_code"] == "DUPLICATE_STEP_ID"


def test_step_envelope_execution_and_native_parity() -> None:
    dag = _diamond_dag()
    py_res = run_smartscript_dag(dag, dry_run=True, force_python=True)

    assert py_res["ok"] is True
    assert py_res["backend"] == "python_fallback"
    assert py_res["execution_order"] == ["fetch", "lint_branch", "type_branch", "merge_gate"]
    assert py_res["waves"] == [["fetch"], ["lint_branch", "type_branch"], ["merge_gate"]]
    assert len(py_res["steps"]) == 4
    assert all(step["ok"] is True and step["exit_code"] == 0 for step in py_res["steps"])

    native_bin = resolve_smartscript_runner_binary()
    if native_bin is not None:
        native_res = run_smartscript_dag(dag, dry_run=True, force_python=False)
        assert native_res["ok"] is True
        assert native_res["backend"] == "blood_native"
        assert native_res["execution_order"] == py_res["execution_order"]
        assert native_res["waves"] == py_res["waves"]
        assert [s["id"] for s in native_res["steps"]] == [s["id"] for s in py_res["steps"]]
        assert all(s["ok"] is True and s["exit_code"] == 0 for s in native_res["steps"])


@pytest.mark.parametrize(
    "forbidden_cmd",
    [
        "blender --background scene.blend --python render.py",
        "reaper -renderproject track.rpp",
        "fluidsynth -ni soundfont.sf2 song.mid",
        "SendMessage(hwnd, WM_SETTEXT, 0, 'hack')",
        "cdp.send('Runtime.evaluate', {'expression': 'document.click()'})",
    ],
)
def test_canon_law_1_hollow_bypass_rejected(forbidden_cmd: str) -> None:
    dag = {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": "canon-law-1-check",
        "steps": [
            {
                "id": "bad_step",
                "kind": "command",
                "depends_on": [],
                "command": forbidden_cmd,
                "payload": "",
            }
        ],
    }
    res = validate_smartscript_dag(dag, force_python=True)
    assert res["ok"] is False
    assert res["error_code"] == "CANON_LAW_1_VIOLATION"

    native_bin = resolve_smartscript_runner_binary()
    if native_bin is not None:
        native_res = validate_smartscript_dag(dag, force_python=False)
        assert native_res["ok"] is False
        assert native_res["error_code"] == "CANON_LAW_1_VIOLATION"


def test_os_headroom_dynamic_parallelism_has_no_invented_caps() -> None:
    headroom = compute_os_headroom_parallelism(step_count=None, per_step_mb=32)
    assert isinstance(headroom["cpu_count"], int) and headroom["cpu_count"] >= 1
    assert isinstance(headroom["recommended_parallelism"], int)
    assert headroom["recommended_parallelism"] >= 1

    bounded_by_steps = compute_os_headroom_parallelism(step_count=2, per_step_mb=32)
    assert 1 <= bounded_by_steps["recommended_parallelism"] <= 2

    bridge_src = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "smartscripts"
        / "blood_runner_bridge.py"
    ).read_text(encoding="utf-8")
    for banned_token in ("HARD_CAP", "MAX_WORKERS", "MAX_TABS", "clamp_"):
        assert banned_token not in bridge_src


def test_benchmark_crucible_receipt_and_honest_backend() -> None:
    sample = build_sample_dag(step_count=4)
    py_bench = benchmark_native_vs_python(sample, iterations=20, force_python=True)
    assert py_bench["ok"] is True
    assert py_bench["backend"] == "python_fallback"
    assert py_bench["parity_ok"] is True
    assert py_bench["python"]["iterations"] == 20
    assert py_bench["python"]["avg_us"] >= 0
    assert "os_headroom" in py_bench

    native_bin = resolve_smartscript_runner_binary()
    if native_bin is not None:
        native_bench = benchmark_native_vs_python(sample, iterations=50, force_python=False)
        assert native_bench["ok"] is True
        assert native_bench["backend"] == "blood_native"
        assert native_bench["parity_ok"] is True
        assert native_bench["native"]["backend"] == "blood_native"
        assert native_bench["native"]["iterations"] == 50
        assert isinstance(native_bench["sub_millisecond_native"], bool)


def test_wheel_safe_imports_no_scripts_dependency() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    targets = [
        repo_root / "fractalpus" / "smartscripts" / "blood_runner_bridge.py",
        repo_root / "fractalpus" / "commands" / "smartscript_native_cmd.py",
    ]
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("scripts"), (
                        f"Forbidden scripts.* import in {path.name}: {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("scripts"), (
                    f"Forbidden scripts.* import in {path.name}: {node.module}"
                )


def test_live_cli_entrypoint_smartscript_native(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert COMMAND_SPEC.name == "smartscript-native"
    parser = build_parser()
    parsed = parser.parse_args(["smartscript-native", "validate", "--force-python", "--json"])
    assert parsed.native_action == "validate"

    dag_file = tmp_path / "dag.json"
    dag_file.write_text(json.dumps(_diamond_dag()), encoding="utf-8")

    rc_val = cli_main(["smartscript-native", "validate", "--input", str(dag_file), "--json"])
    assert rc_val == 0
    val_payload = json.loads(capsys.readouterr().out)
    assert val_payload["ok"] is True
    assert val_payload["waves"] == [["fetch"], ["lint_branch", "type_branch"], ["merge_gate"]]

    rc_run = cli_main(
        ["smartscript-native", "run", "--input", str(dag_file), "--dry-run", "--json"]
    )
    assert rc_run == 0
    run_payload = json.loads(capsys.readouterr().out)
    assert run_payload["ok"] is True
    assert len(run_payload["steps"]) == 4

    rc_bench = cli_main(["smartscript-native", "bench", "--iterations", "20", "--json"])
    assert rc_bench == 0
    bench_payload = json.loads(capsys.readouterr().out)
    assert bench_payload["ok"] is True
    assert "python" in bench_payload


def test_commands_registry_discovers_and_invokes_smartscript_native(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    by_name = fractalpus.commands.discover_commands()
    assert "smartscript-native" in by_name
    spec = by_name["smartscript-native"]
    assert spec is COMMAND_SPEC
    assert spec.group == "smartscripts"

    parser = build_parser()
    subparsers = next(
        action for action in parser._actions if hasattr(action, "choices") and action.choices
    )
    assert "smartscript-native" in subparsers.choices

    dag_file = tmp_path / "registry_dag.json"
    dag_file.write_text(json.dumps(_diamond_dag()), encoding="utf-8")

    args = parser.parse_args(
        ["smartscript-native", "validate", "--input", str(dag_file), "--force-python", "--json"]
    )
    rc = spec.handler(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["backend"] == "python_fallback"
    assert payload["execution_order"] == ["fetch", "lint_branch", "type_branch", "merge_gate"]
    assert payload["waves"] == [["fetch"], ["lint_branch", "type_branch"], ["merge_gate"]]
