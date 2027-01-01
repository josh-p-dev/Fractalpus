"""Tests for CV-3 #8440 native Blood S0 DAG executor bridge and wiring.

Pure stdlib tests (pytest-compatible, zero mock theater):
- Real stub subprocess executable invoked via ``native_bin`` verifies the
  ``runtime_engine="native_s0"`` cutover path and canonical SHA-256 parity.
- Transparent fallback verifies ``runtime_engine="python_fallback"`` when the
  native runtime binary is absent or disabled.
- Fail-closed cycle, self-cycle, duplicate ID, and missing dependency rejection
  prove zero nodes execute on invalid DAGs.
- Adversarial failure halt (exception and real non-zero subprocess exit) halts
  dependent downstream nodes deterministically while recording exact
  ``failed_node_id`` and allowing independent branches to succeed.
- Wiring test confirms ``dag_executor.py`` re-exports and delegates through
  ``s0_dag_bridge.py``.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import dag_executor
from fractalpus.smartscripts.dag import DagNode, DagPlan
from fractalpus.smartscripts.s0_dag_bridge import (
    RUNTIME_ENGINE_FALLBACK,
    RUNTIME_ENGINE_NATIVE,
    S0DagNode,
    S0DagValidationError,
    dispatch_s0_node,
    execute_s0_dag,
    resolve_s0_runtime_binary,
    topological_sort_s0_dag,
    verify_s0_dag_parity,
)

_STUB_SCRIPT = r"""
import json, re, sys

VAR_RE = re.compile(r"\$\{([^{}]+)\}|\{\{([^{}]+)\}\}")

def bind(text, inputs, outputs):
    def repl(m):
        expr = (m.group(1) or m.group(2) or "").strip()
        if expr.startswith("steps.") and expr.endswith(".output"):
            sid = expr[len("steps."):-len(".output")].strip()
            return str(outputs.get(sid, ""))
        if expr in inputs:
            return str(inputs[expr])
        return m.group(0)
    return VAR_RE.sub(repl, text)

def main():
    req = json.loads(sys.stdin.read())
    inputs = dict(req.get("inputs") or {})
    steps = list(req.get("steps") or [])
    order = []
    outputs = {}
    receipts = []
    ok = True
    error = ""
    error_code = ""
    for step in steps:
        sid = str(step.get("id") or "")
        kind = str(step.get("kind") or "pure_transform")
        order.append(sid)
        if kind == "command":
            argv = [bind(str(a), inputs, outputs) for a in (step.get("argv") or [])]
            out = " ".join(argv)
            outputs[sid] = out
            receipts.append({
                "id": sid,
                "kind": "command",
                "ok": True,
                "exit_code": 0,
                "output": out,
                "bound_argv": argv,
                "error": "",
            })
        else:
            op = str(step.get("op") or "identity").lower()
            raw = str(step.get("template") or step.get("value") or step.get("input") or "")
            bound = bind(raw, inputs, outputs)
            if op == "upper":
                bound = bound.upper()
            elif op == "lower":
                bound = bound.lower()
            elif op == "strip":
                bound = bound.strip()
            outputs[sid] = bound
            receipts.append({
                "id": sid,
                "kind": "pure_transform",
                "ok": True,
                "exit_code": 0,
                "output": bound,
                "bound_argv": [],
                "error": "",
            })
    resp = {
        "schema_version": "smartscript.v2",
        "ok": ok,
        "backend": "native_blood_s0",
        "workflow_id": str(req.get("workflow_id") or ""),
        "dry_run": bool(req.get("dry_run", True)),
        "error": error,
        "error_code": error_code,
        "execution_order": order,
        "coerced_inputs": {str(k): str(v) for k, v in inputs.items()},
        "steps": receipts,
        "elapsed_us": 42,
        "native_elapsed_ms": 0.042,
    }
    sys.stdout.write(json.dumps(resp) + "\n")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
"""


def _write_native_stub(tmp_path: Path) -> Path:
    py_file = tmp_path / "native_s0_stub.py"
    py_file.write_text(_STUB_SCRIPT, encoding="utf-8")
    if os.name == "nt":
        wrapper = tmp_path / "native_s0_stub.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{py_file}"\r\n', encoding="utf-8")
        return wrapper
    wrapper = tmp_path / "native_s0_stub.sh"
    wrapper.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_file}"\n', encoding="utf-8")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return wrapper


def test_native_cutover_and_byte_equivalent_parity(tmp_path: Path) -> None:
    stub = _write_native_stub(tmp_path)
    nodes = [
        S0DagNode(id="b", depends_on=("a",), template="{{steps.a.output}}!", op="upper"),
        S0DagNode(id="a", template="hello ${name}"),
        S0DagNode(id="c", depends_on=("b",), template="  ${steps.b.output}  ", op="strip"),
    ]
    native_receipt = execute_s0_dag(
        nodes,
        inputs={"name": "world"},
        workflow_id="cv3_parity",
        dry_run=True,
        prefer_native=True,
        native_bin=stub,
    )
    fallback_receipt = execute_s0_dag(
        nodes,
        inputs={"name": "world"},
        workflow_id="cv3_parity",
        dry_run=True,
        prefer_native=False,
    )

    assert native_receipt.ok is True
    assert native_receipt.runtime_engine == RUNTIME_ENGINE_NATIVE
    assert fallback_receipt.ok is True
    assert fallback_receipt.runtime_engine == RUNTIME_ENGINE_FALLBACK
    assert native_receipt.execution_order == ("a", "b", "c")
    assert fallback_receipt.execution_order == ("a", "b", "c")
    assert native_receipt.outputs == {"a": "hello world", "b": "HELLO WORLD!", "c": "HELLO WORLD!"}
    assert native_receipt.outputs == fallback_receipt.outputs
    assert native_receipt.canonical_sha256 == fallback_receipt.canonical_sha256
    assert native_receipt.binary_sha256 is not None

    parity = verify_s0_dag_parity(
        nodes,
        inputs={"name": "world"},
        workflow_id="cv3_parity",
        dry_run=True,
        native_bin=stub,
    )
    assert parity["parity_ok"] is True
    assert parity["used_native"] is True
    assert parity["native_runtime_engine"] == RUNTIME_ENGINE_NATIVE
    assert parity["python_runtime_engine"] == RUNTIME_ENGINE_FALLBACK
    assert parity["native_sha256"] == parity["python_sha256"]
    assert parity["mismatches"] == []


def test_python_fallback_when_native_binary_absent(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist_runtime.bin"
    assert resolve_s0_runtime_binary(native_bin=missing) is None

    nodes = [
        S0DagNode(id="step1", template="value=${x}"),
        S0DagNode(id="step2", depends_on=("step1",), template="{{steps.step1.output}}:ok"),
    ]
    receipt = execute_s0_dag(
        nodes,
        inputs={"x": "42"},
        workflow_id="cv3_fallback",
        prefer_native=True,
        native_bin=missing,
    )
    assert receipt.ok is True
    assert receipt.runtime_engine == RUNTIME_ENGINE_FALLBACK
    assert receipt.fallback_reason == "native_binary_unavailable"
    assert receipt.outputs == {"step1": "value=42", "step2": "value=42:ok"}


def test_dispatch_single_s0_node(tmp_path: Path) -> None:
    stub = _write_native_stub(tmp_path)
    node = S0DagNode(id="solo", template="hi ${who}", op="upper")

    native_nr = dispatch_s0_node(node, inputs={"who": "dev"}, native_bin=stub)
    assert native_nr.status == "ok"
    assert native_nr.runtime_engine == RUNTIME_ENGINE_NATIVE
    assert native_nr.output == "HI DEV"

    fallback_nr = dispatch_s0_node(node, inputs={"who": "dev"}, prefer_native=False)
    assert fallback_nr.status == "ok"
    assert fallback_nr.runtime_engine == RUNTIME_ENGINE_FALLBACK
    assert fallback_nr.output == "HI DEV"


def test_cycle_and_invalid_graph_reject_before_any_execution() -> None:
    executed: list[str] = []

    def _track(node_name: str) -> Any:
        def _run(_ctx: dict[str, Any]) -> str:
            executed.append(node_name)
            return node_name

        return _run

    # Self-cycle
    with pytest.raises(S0DagValidationError) as self_exc:
        execute_s0_dag([S0DagNode(id="self", depends_on=("self",), handler=_track("self"))])
    assert self_exc.value.code == "CYCLE_DETECTED"
    assert executed == []

    # Multi-node cycle with an otherwise runnable independent root
    with pytest.raises(S0DagValidationError) as cycle_exc:
        execute_s0_dag(
            [
                S0DagNode(id="root", handler=_track("root")),
                S0DagNode(id="a", depends_on=("b",), handler=_track("a")),
                S0DagNode(id="b", depends_on=("a",), handler=_track("b")),
            ]
        )
    assert cycle_exc.value.code == "CYCLE_DETECTED"
    assert executed == []

    # Missing dependency
    with pytest.raises(S0DagValidationError) as miss_exc:
        topological_sort_s0_dag(
            [S0DagNode(id="a", depends_on=("ghost",), handler=_track("a"))]
        )
    assert miss_exc.value.code == "MISSING_DEPENDENCY"
    assert executed == []

    # Duplicate step ID
    with pytest.raises(S0DagValidationError) as dup_exc:
        topological_sort_s0_dag(
            [
                S0DagNode(id="dup", handler=_track("dup1")),
                S0DagNode(id="dup", handler=_track("dup2")),
            ]
        )
    assert dup_exc.value.code == "DUPLICATE_STEP_ID"
    assert executed == []


def test_adversarial_exception_halts_dependents_and_keeps_independent() -> None:
    executed: list[str] = []

    def _ok(name: str) -> Any:
        def _fn(_ctx: dict[str, Any]) -> str:
            executed.append(name)
            return f"done:{name}"

        return _fn

    def _boom(_ctx: dict[str, Any]) -> str:
        executed.append("fail_node")
        raise RuntimeError("boom_in_s0")

    nodes = [
        S0DagNode(id="root", handler=_ok("root")),
        S0DagNode(id="fail_node", depends_on=("root",), handler=_boom),
        S0DagNode(id="child", depends_on=("fail_node",), handler=_ok("child")),
        S0DagNode(id="grandchild", depends_on=("child",), handler=_ok("grandchild")),
        S0DagNode(id="independent", handler=_ok("independent")),
    ]
    receipt = execute_s0_dag(nodes, workflow_id="cv3_adv_exc")

    assert receipt.ok is False
    assert receipt.failed_node_id == "fail_node"
    assert receipt.halted_node_ids == ("child", "grandchild")
    assert executed == ["root", "fail_node", "independent"]
    assert receipt.outputs == {"root": "done:root", "independent": "done:independent"}

    by_id = {nr.node_id: nr for nr in receipt.node_receipts}
    assert by_id["fail_node"].status == "failed"
    assert "boom_in_s0" in by_id["fail_node"].error
    assert by_id["child"].status == "halted"
    assert by_id["child"].halt_reason == "dependency_failed:fail_node"
    assert by_id["grandchild"].status == "halted"
    assert by_id["grandchild"].halt_reason == "dependency_failed:child"
    assert by_id["independent"].status == "ok"


def test_adversarial_nonzero_subprocess_halts_dependents(tmp_path: Path) -> None:
    fail_script = tmp_path / "fail_exit7.py"
    fail_script.write_text(
        "import sys\nsys.stderr.write('kaboom')\nsys.exit(7)\n",
        encoding="utf-8",
    )
    nodes = [
        S0DagNode(
            id="cmd_fail",
            kind="command",
            argv=(sys.executable, str(fail_script)),
        ),
        S0DagNode(
            id="downstream",
            kind="pure_transform",
            depends_on=("cmd_fail",),
            template="{{steps.cmd_fail.output}}",
        ),
        S0DagNode(
            id="indep_ok",
            kind="pure_transform",
            template="still_runs",
        ),
    ]
    receipt = execute_s0_dag(
        nodes,
        workflow_id="cv3_adv_proc",
        dry_run=False,
        prefer_native=False,
    )

    assert receipt.ok is False
    assert receipt.failed_node_id == "cmd_fail"
    assert receipt.halted_node_ids == ("downstream",)
    by_id = {nr.node_id: nr for nr in receipt.node_receipts}
    assert by_id["cmd_fail"].status == "failed"
    assert by_id["cmd_fail"].exit_code == 7
    assert "kaboom" in by_id["cmd_fail"].error
    assert by_id["downstream"].status == "halted"
    assert by_id["downstream"].halt_reason == "dependency_failed:cmd_fail"
    assert by_id["indep_ok"].status == "ok"
    assert by_id["indep_ok"].output == "still_runs"


def test_dag_executor_reexports_and_delegates_to_s0_bridge(tmp_path: Path) -> None:
    assert dag_executor.execute_s0_dag is execute_s0_dag
    assert dag_executor.topological_sort_s0_dag is topological_sort_s0_dag
    assert dag_executor.verify_s0_dag_parity is verify_s0_dag_parity
    assert dag_executor.dispatch_s0_node is dispatch_s0_node

    stub = _write_native_stub(tmp_path)
    plan = DagPlan(
        plan_id="cv3_executor_bridge",
        nodes=(
            DagNode(id="n1", kind="det", spec={"ref": "s0:n1", "template": "hi ${name}"}),
            DagNode(
                id="n2",
                kind="det",
                depends_on=("n1",),
                spec={"ref": "s0:n2", "template": "{{steps.n1.output}}!", "op": "upper"},
            ),
        ),
        topo_order=("n1", "n2"),
    )
    executor = dag_executor.HybridDagExecutor(
        dry_run=True,
        prefer_native=True,
        native_bin=stub,
        enforce_ifc=False,
    )
    res = executor.try_native_blood_fast_path(plan, context={"name": "world"})
    assert isinstance(res, dict)
    assert res["used_native"] is True
    assert res["ok"] is True
    assert res["execution_order"] == ["n1", "n2"]
    assert res["steps"][0]["output"] == "hi world"
    assert res["steps"][1]["output"] == "HI WORLD!"
