"""EI-1: Truthful step/callable semantics & operational-vs-outcome separation (Refs #10114)."""

from __future__ import annotations

import types
from typing import Any

import pytest

from fractalpus.smartscripts.cerebellum_cells.compiler.ingest import (
    _extract_step_from_ghost_dict,
)
from fractalpus.smartscripts.compiler import SmartScriptCompiler
from fractalpus.smartscripts.dag_cells.dag_receipt_builder import (
    resolve_step_succeeded,
)
from fractalpus.smartscripts.recorder import TrajectoryRecorder
from fractalpus.strangler_cells.dag_executor_runtime_helpers import execute_step_once


def _make_step(
    *,
    step_index: int = 0,
    step_kind: str = "python_callable",
    action: str = "probe",
    expected_exit_code: int = 0,
    timeout_s: float = 10.0,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        step_index=step_index,
        step_kind=step_kind,
        action=action,
        expected_exit_code=expected_exit_code,
        timeout_s=timeout_s,
    )


def _make_runtime(
    *,
    callables: dict[str, Any] | None = None,
    gh_adapter: Any = None,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        callable_registry=callables or {},
        gh_adapter=gh_adapter,
    )


class TestDagExecutorCallableSemantics:
    @pytest.mark.parametrize(
        "payload",
        [
            {"ok": False, "reason": "no session"},
            {"success": False, "reason": "auth expired"},
            {"succeeded": False},
            {"passed": False, "error_message": "assertion mismatch"},
            {"ok": False, "exit_code": 0, "reason": "contradictory zero exit"},
        ],
    )
    def test_python_callable_explicit_false_payload_marks_failed(self, payload: dict[str, Any]) -> None:
        rt = _make_runtime(callables={"probe": lambda: payload})
        res = execute_step_once(rt, _make_step(step_kind="python_callable"), {}, {})

        assert res["succeeded"] is False
        assert res["operational_ok"] is True
        assert res["product_verdict"] == "failed"
        assert res["outcome_verified"] is False
        assert res["error_message"]

    def test_python_callable_operational_vs_outcome_separation(self) -> None:
        rt = _make_runtime(
            callables={
                "diag": lambda: {
                    "operational_ok": True,
                    "product_verdict": "failed",
                    "ok": False,
                    "reason": "endpoint returned 503",
                }
            }
        )
        res = execute_step_once(rt, _make_step(step_kind="python_callable", action="diag"), {}, {})

        assert res["operational_ok"] is True
        assert res["product_verdict"] == "failed"
        assert res["outcome_verified"] is False
        assert res["succeeded"] is False
        assert res["exit_code"] == 1
        assert "503" in res["error_message"]

    def test_python_callable_exception_marks_operational_not_ok(self) -> None:
        def _boom() -> dict[str, Any]:
            raise RuntimeError("crash")

        rt = _make_runtime(callables={"boom": _boom})
        res = execute_step_once(rt, _make_step(step_kind="python_callable", action="boom"), {}, {})

        assert res["operational_ok"] is False
        assert res["succeeded"] is False
        assert res["product_verdict"] == "failed"
        assert res["outcome_verified"] is False
        assert res["exit_code"] == 1

    def test_python_callable_plain_dict_stays_succeeded_with_unknown_verdict(self) -> None:
        rt = _make_runtime(callables={"calc": lambda: {"answer": 42}})
        res = execute_step_once(rt, _make_step(step_kind="python_callable", action="calc"), {}, {})

        assert res["succeeded"] is True
        assert res["operational_ok"] is True
        assert res["product_verdict"] == "unknown"
        assert res["outcome_verified"] is None
        assert res["outputs"] == {"answer": 42}

    @pytest.mark.parametrize(
        "payload",
        [
            {"ok": False, "reason": "no session"},
            {"success": False, "reason": "rate limited"},
            {"passed": False},
            {"succeeded": False, "exit_code": 0},
        ],
    )
    def test_gh_action_explicit_false_payload_marks_failed(self, payload: dict[str, Any]) -> None:
        rt = _make_runtime(gh_adapter=lambda _step, _params: payload)
        res = execute_step_once(rt, _make_step(step_kind="gh_action", action="gh_pr"), {}, {})

        assert res["succeeded"] is False
        assert res["operational_ok"] is True
        assert res["product_verdict"] == "failed"
        assert res["outcome_verified"] is False
        assert res["error_message"]


class TestRecorderCallableSemantics:
    @pytest.mark.parametrize(
        "payload",
        [
            {"ok": False, "reason": "no session"},
            {"success": False, "reason": "missing token"},
            {"succeeded": False},
            {"passed": False},
            {"ok": False, "exit_code": 0},
        ],
    )
    def test_run_callable_explicit_false_payload_marks_failed(self, payload: dict[str, Any]) -> None:
        rec = TrajectoryRecorder(workflow_name="ei1-test")
        step = rec.run_callable(lambda: payload, callable_name="probe")

        assert step.succeeded is False
        assert step.exit_code == 1
        assert step.stderr
        assert step.outputs == payload

    def test_run_callable_diagnostic_verdict_failed_marks_failed(self) -> None:
        rec = TrajectoryRecorder(workflow_name="ei1-test")
        payload = {"operational_ok": True, "product_verdict": "failed", "reason": "regression"}
        step = rec.run_callable(lambda: payload, callable_name="diag")

        assert step.succeeded is False
        assert step.exit_code == 1
        assert "regression" in step.stderr

    def test_run_callable_ok_dict_stays_succeeded(self) -> None:
        rec = TrajectoryRecorder(workflow_name="ei1-test")
        step = rec.run_callable(lambda: {"ok": True, "value": 7}, callable_name="healthy")

        assert step.succeeded is True
        assert step.exit_code == 0
        assert step.outputs == {"ok": True, "value": 7}


class TestNoDefaultTrueCoercion:
    def test_ingest_missing_succeeded_stays_none(self) -> None:
        step, step_ok = _extract_step_from_ghost_dict(
            {"status": "UNKNOWN_STATUS", "modality": "cli", "action": "exec"},
            0,
        )
        assert step_ok is None
        assert step.succeeded is None

    def test_ingest_explicit_succeeded_preserved(self) -> None:
        step_t, ok_t = _extract_step_from_ghost_dict(
            {"status": "UNKNOWN_STATUS", "modality": "cli", "action": "exec", "succeeded": True},
            0,
        )
        assert ok_t is True
        assert step_t.succeeded is True

        step_f, ok_f = _extract_step_from_ghost_dict(
            {"status": "UNKNOWN_STATUS", "modality": "cli", "action": "exec", "succeeded": False},
            0,
        )
        assert ok_f is False
        assert step_f.succeeded is False

    def test_dag_receipt_builder_missing_succeeded_stays_none(self) -> None:
        assert resolve_step_succeeded({"step_index": 0, "outputs": {}}) is None
        assert resolve_step_succeeded({"succeeded": None}) is None
        assert resolve_step_succeeded({"succeeded": "yes"}) is None
        assert resolve_step_succeeded({"succeeded": False}) is False
        assert resolve_step_succeeded({"succeeded": True}) is True

    def test_compiler_prune_noise_steps_does_not_treat_missing_succeeded_as_true(self) -> None:
        compiler = SmartScriptCompiler(min_verified_runs=1, require_live_provenance=False)

        def _fake_step(idx: int, succeeded: bool | None | str) -> types.SimpleNamespace:
            ns = types.SimpleNamespace(
                step_index=idx,
                modality="cli",
                action="exec",
                params={},
                desktop_anchor=None,
                browser_anchor=None,
                cli_anchor=None,
            )
            if succeeded != "OMIT":
                ns.succeeded = succeeded
            return ns

        s_failed = _fake_step(0, False)
        s_missing = _fake_step(1, "OMIT")
        s_none = _fake_step(2, None)
        s_ok = _fake_step(3, True)

        # Without a confirmed succeeded=True step later, failed & unknown must NOT be pruned.
        pruned_no_success = compiler.prune_noise_steps([s_failed, s_missing, s_none])
        assert len(pruned_no_success) == 3

        # With a confirmed succeeded=True step later, only explicit succeeded=False is pruned.
        pruned_with_success = compiler.prune_noise_steps([s_failed, s_missing, s_none, s_ok])
        assert s_failed not in pruned_with_success
        assert s_missing in pruned_with_success
        assert s_none in pruned_with_success
        assert s_ok in pruned_with_success
