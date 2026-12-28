"""Unit and integration tests for SmartScript DRY/inheritance and agentic_explore DAG integration (#3757)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import types
from typing import Any

import pytest

import fractalpus.smartscripts as smartscripts_pkg
from fractalpus.smartscripts.dag import (
    ACTIVE_NODE_KINDS,
    DagNode,
    DagPlan,
    DagValidationError,
    compile_dag,
    lift_plan,
)
from fractalpus.smartscripts.dag_executor import HybridDagExecutor

_NEW_SUBMODULES = ("agentic_engine", "base", "mixins")

_EXPECTED_LAZY_EXPORTS: dict[str, str] = {
    # agentic_engine (7)
    "SmartScriptAgenticEngine": "agentic_engine",
    "Toolset": "agentic_engine",
    "ToolSpec": "agentic_engine",
    "AgenticEngineHooks": "agentic_engine",
    "AgenticEngineReceipt": "agentic_engine",
    "default_curiosity_toolset": "agentic_engine",
    "scoped_actuation_toolset": "agentic_engine",
    # base (2)
    "SmartScript": "base",
    "SmartScriptRunReceipt": "base",
    # mixins (6)
    "resolve_smartscript_inheritance": "mixins",
    "InheritanceCycleError": "mixins",
    "TemplateNotFoundError": "mixins",
    "DoctrineGroundedMixin": "mixins",
    "AirgapSafeMixin": "mixins",
    "CuriousS2Mixin": "mixins",
}


class _FakeAgenticEngine:
    def __init__(self, response: dict[str, Any]) -> None:
        self._response = response
        self.calls: list[dict[str, Any]] = []

    def run(
        self,
        goal: str,
        *,
        context: dict[str, Any] | None = None,
        initial_files: list[str] | None = None,
        output_schema: Any = None,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "goal": goal,
                "context": context,
                "initial_files": initial_files,
                "output_schema": output_schema,
            }
        )
        return dict(self._response)


def _build_det_to_agentic_plan(
    plan_id: str = "det-to-agentic",
    *,
    extra_spec: dict[str, Any] | None = None,
) -> DagPlan:
    spec: dict[str, Any] = {
        "goal": "Investigate failing check and summarize root cause",
        "initial_files": ["README.md"],
        "output_schema": "json_object",
        "jev_pre_gate": True,
        "jev_final_check": True,
    }
    if extra_spec:
        spec.update(extra_spec)
    return compile_dag(
        plan_id,
        [
            DagNode(id="det_seed", kind="det", spec={"callable": "seed"}),
            DagNode(
                id="explore_root_cause",
                kind="agentic_explore",
                depends_on=("det_seed",),
                spec=spec,
            ),
        ],
    )


# ---------------------------------------------------------------------------
# 1. DAG IR validation for agentic_explore
# ---------------------------------------------------------------------------


def test_active_node_kinds_includes_agentic_explore() -> None:
    assert "agentic_explore" in ACTIVE_NODE_KINDS


def test_agentic_explore_dag_node_valid_goal_and_prompt() -> None:
    node_goal = DagNode(
        id="exp_goal",
        kind="agentic_explore",
        spec={
            "goal": "Find the regression commit",
            "initial_files": ["a.py", "b.py"],
            "toolset": "curiosity",
            "jev_pre_gate": True,
            "jev_final_check": False,
            "system_prompt": "Be concise and evidence-backed.",
            "model": "test/model-slug",
            "output_schema": {"summary": "str"},
            "max_tokens": 512,
        },
    )
    assert node_goal.kind == "agentic_explore"
    assert node_goal.spec["initial_files"] == ["a.py", "b.py"]
    assert node_goal.spec["toolset"] == "curiosity"
    assert node_goal.spec["jev_pre_gate"] is True
    assert node_goal.spec["jev_final_check"] is False
    assert node_goal.spec["system_prompt"] == "Be concise and evidence-backed."
    assert node_goal.spec["model"] == "test/model-slug"

    node_prompt = DagNode(
        id="exp_prompt",
        kind="agentic_explore",
        spec={"prompt": "Inspect recent test failures"},
    )
    assert node_prompt.kind == "agentic_explore"
    assert node_prompt.spec["prompt"] == "Inspect recent test failures"


@pytest.mark.parametrize(
    "bad_spec",
    [
        {},
        {"goal": ""},
        {"goal": "   "},
        {"prompt": ""},
        {"prompt": "   \t\n  "},
    ],
)
def test_agentic_explore_rejects_missing_or_empty_goal_and_prompt(
    bad_spec: dict[str, Any],
) -> None:
    with pytest.raises(DagValidationError, match="goal"):
        DagNode(id="missing_goal", kind="agentic_explore", spec=bad_spec)


@pytest.mark.parametrize("bad_schema", ["invalid_mode", "xml", 123, ["a"]])
def test_agentic_explore_rejects_invalid_output_schema(bad_schema: Any) -> None:
    with pytest.raises(DagValidationError, match="output_schema"):
        DagNode(
            id="bad_schema",
            kind="agentic_explore",
            spec={"goal": "Check logs", "output_schema": bad_schema},
        )


@pytest.mark.parametrize("bad_max_tokens", [True, False, 0, -1, "100"])
def test_agentic_explore_rejects_invalid_max_tokens(bad_max_tokens: Any) -> None:
    with pytest.raises(DagValidationError, match="max_tokens"):
        DagNode(
            id="bad_tokens",
            kind="agentic_explore",
            spec={"goal": "Check logs", "max_tokens": bad_max_tokens},
        )


def test_agentic_explore_rejects_g9_timer_triggers() -> None:
    with pytest.raises(DagValidationError, match="G9 violation"):
        DagNode(
            id="bad_cron",
            kind="agentic_explore",
            spec={"goal": "Poll status", "trigger": "cron"},
        )


@pytest.mark.parametrize("bad_flag", ["true", 1, 0, []])
def test_agentic_explore_rejects_non_bool_jev_pre_gate(bad_flag: Any) -> None:
    with pytest.raises(DagValidationError, match="jev_pre_gate"):
        DagNode(
            id="bad_gate",
            kind="agentic_explore",
            spec={"goal": "Verify claims", "jev_pre_gate": bad_flag},
        )


# ---------------------------------------------------------------------------
# 2. Lazy inheritance resolution via lift_plan & DagPlan.from_dict
# ---------------------------------------------------------------------------


def test_lift_plan_and_from_dict_resolve_extends_and_mixins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_calls: list[dict[str, Any]] = []
    fake_mixins = types.ModuleType("fractalpus.smartscripts.mixins")

    def _fake_resolve(
        raw: dict[str, Any],
        *,
        search_dirs: Any = None,
        registry: Any = None,
    ) -> dict[str, Any]:
        recorded_calls.append(
            {
                "raw": dict(raw),
                "search_dirs": search_dirs,
                "registry": registry,
            }
        )
        return {
            "schema_version": "smartscript.v2",
            "plan_id": raw.get("plan_id", "inherited-plan"),
            "nodes": [
                {"id": "det_prep", "kind": "det", "spec": {"callable": "prep"}},
                {
                    "id": "exp_node",
                    "kind": "agentic_explore",
                    "depends_on": ["det_prep"],
                    "spec": {"goal": "Explore inherited template"},
                },
            ],
        }

    fake_mixins.resolve_smartscript_inheritance = _fake_resolve  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.smartscripts.mixins", fake_mixins)

    search_dirs = ["/tmp/templates"]
    registry = {"base_tpl": {"schema_version": "smartscript.v2", "nodes": []}}

    raw_extends = {
        "schema_version": "smartscript.v2",
        "plan_id": "via-lift",
        "extends": "base_tpl",
        "mixins": ["doctrine_grounded"],
        "search_dirs": search_dirs,
        "registry": registry,
    }
    lifted = lift_plan(raw_extends)
    assert lifted.plan_id == "via-lift"
    assert [n.kind for n in lifted.nodes] == ["det", "agentic_explore"]

    raw_mixins = {
        "schema_version": "smartscript.v2",
        "plan_id": "via-from-dict",
        "mixins": ["curious_s2"],
        "search_dirs": search_dirs,
        "registry": registry,
    }
    parsed = DagPlan.from_dict(raw_mixins)
    assert parsed.plan_id == "via-from-dict"
    assert [n.kind for n in parsed.nodes] == ["det", "agentic_explore"]

    assert len(recorded_calls) == 2
    for call in recorded_calls:
        assert call["search_dirs"] == search_dirs
        assert call["registry"] == registry


# ---------------------------------------------------------------------------
# 3. HybridDagExecutor execution of det -> agentic_explore DAGs
# ---------------------------------------------------------------------------


def test_executor_agentic_explore_ok_and_jsonl_receipt(tmp_path: Path) -> None:
    agentic_payload = {
        "status": "ok",
        "served_model": "test/served-model-v1",
        "jev_call_ids": ["jev-call-001", "jev-call-002"],
        "tokens_used": 420,
        "input_tokens": 300,
        "output_tokens": 120,
        "estimated_cost_usd": 0.0012,
        "tools_invoked": ["read_file", "search_text"],
        "summary": "Root cause identified",
    }
    engine = _FakeAgenticEngine(agentic_payload)
    plan = _build_det_to_agentic_plan("agentic-ok")

    executor = HybridDagExecutor(
        callables={"seed": lambda: {"ticket": "3757"}},
        agentic_engine=engine,
        repo_root=tmp_path,
    )
    receipt = executor.execute(plan)

    assert receipt.status == "ok"
    assert len(engine.calls) == 1
    assert engine.calls[0]["context"]["det_seed"] == {"ticket": "3757"}
    assert engine.calls[0]["initial_files"] == ["README.md"]
    assert engine.calls[0]["output_schema"] == "json_object"

    node_receipt = next(r for r in receipt.node_receipts if r.node_id == "explore_root_cause")
    assert node_receipt.execution_tier == "tier_2_5_agentic_explore"
    assert node_receipt.status == "ok"
    assert node_receipt.output["g8_verdict"] == "proceed"
    assert node_receipt.output["agentic_receipt"] == agentic_payload
    assert node_receipt.model_id == "test/served-model-v1"
    assert node_receipt.jev_call_id == "jev-call-001"
    assert node_receipt.tokens_used == 420

    jsonl_path = tmp_path / "dag_receipts.jsonl"
    receipt.write_jsonl(jsonl_path)
    lines = [line for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line]
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    explore_entry = next(
        nr for nr in parsed["node_receipts"] if nr["node_id"] == "explore_root_cause"
    )
    assert explore_entry["output"]["agentic_receipt"] == agentic_payload


def test_executor_agentic_explore_intelligence_unavailable() -> None:
    engine = _FakeAgenticEngine(
        {"status": "intelligence_unavailable", "error": "provider offline"}
    )
    plan = _build_det_to_agentic_plan("agentic-intel-unavail")
    executor = HybridDagExecutor(
        callables={"seed": lambda: {"ticket": "3757"}},
        agentic_engine=engine,
    )
    receipt = executor.execute(plan)

    node_receipt = next(r for r in receipt.node_receipts if r.node_id == "explore_root_cause")
    assert node_receipt.status == "escalated"
    assert node_receipt.output["g8_verdict"] == "escalate"
    assert receipt.status == "escalated"


def test_executor_agentic_explore_escalated() -> None:
    engine = _FakeAgenticEngine(
        {"status": "escalated", "reason": "ambiguous failure signature"}
    )
    plan = _build_det_to_agentic_plan("agentic-escalated")
    executor = HybridDagExecutor(
        callables={"seed": lambda: {"ticket": "3757"}},
        agentic_engine=engine,
    )
    receipt = executor.execute(plan)

    node_receipt = next(r for r in receipt.node_receipts if r.node_id == "explore_root_cause")
    assert node_receipt.status == "escalated"
    assert node_receipt.output["g8_verdict"] == "escalate"


@pytest.mark.parametrize("non_ok_status", ["hold", "error"])
def test_executor_agentic_explore_hold_and_error(non_ok_status: str) -> None:
    engine = _FakeAgenticEngine({"status": non_ok_status, "reason": f"returned {non_ok_status}"})
    plan = _build_det_to_agentic_plan(f"agentic-{non_ok_status}")
    executor = HybridDagExecutor(
        callables={"seed": lambda: {"ticket": "3757"}},
        agentic_engine=engine,
    )
    receipt = executor.execute(plan)

    node_receipt = next(r for r in receipt.node_receipts if r.node_id == "explore_root_cause")
    assert node_receipt.status == "escalated"
    assert node_receipt.output["g8_verdict"] == "hold"


def test_executor_agentic_explore_lazy_import_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    instantiated: list[dict[str, Any]] = []
    run_calls: list[dict[str, Any]] = []

    class _LazySmartScriptAgenticEngine:
        def __init__(self, **kwargs: Any) -> None:
            instantiated.append(dict(kwargs))

        def run(
            self,
            goal: str,
            *,
            context: dict[str, Any] | None = None,
            initial_files: list[str] | None = None,
            output_schema: Any = None,
        ) -> dict[str, Any]:
            run_calls.append(
                {
                    "goal": goal,
                    "context": context,
                    "initial_files": initial_files,
                    "output_schema": output_schema,
                }
            )
            return {
                "status": "ok",
                "served_model": "lazy/model",
                "jev_call_ids": ["lazy-jev-1"],
                "tokens_used": 99,
                "tools_invoked": ["list_files"],
            }

    fake_mod = types.ModuleType("fractalpus.smartscripts.agentic_engine")
    fake_mod.SmartScriptAgenticEngine = _LazySmartScriptAgenticEngine  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.smartscripts.agentic_engine", fake_mod)

    plan = _build_det_to_agentic_plan(
        "agentic-lazy",
        extra_spec={
            "toolset": "curiosity",
            "system_prompt": "Follow evidence.",
            "model": "custom/model",
        },
    )
    executor = HybridDagExecutor(
        callables={"seed": lambda: {"ok": True}},
        repo_root=tmp_path,
    )
    receipt = executor.execute(plan)

    assert receipt.status == "ok"
    assert len(instantiated) == 1
    assert instantiated[0]["repo_root"] == tmp_path
    assert instantiated[0]["toolset"] == "curiosity"
    assert instantiated[0]["system_prompt"] == "Follow evidence."
    assert instantiated[0]["model"] == "custom/model"
    assert instantiated[0]["jev_pre_gate"] is True
    assert instantiated[0]["jev_final_check"] is True
    assert len(run_calls) == 1
    assert run_calls[0]["goal"] == "Investigate failing check and summarize root cause"
    assert run_calls[0]["initial_files"] == ["README.md"]
    assert run_calls[0]["output_schema"] == "json_object"


# ---------------------------------------------------------------------------
# 4. __init__.py PEP 562 lazy export registration
# ---------------------------------------------------------------------------


def test_init_lazy_export_registration() -> None:
    assert len(_EXPECTED_LAZY_EXPORTS) == 15
    for submod in _NEW_SUBMODULES:
        assert submod in smartscripts_pkg._SUBMODULES
        assert submod in smartscripts_pkg.__all__

    for symbol, expected_submod in _EXPECTED_LAZY_EXPORTS.items():
        assert smartscripts_pkg._SYMBOL_TO_SUBMODULE[symbol] == expected_submod
        assert symbol in smartscripts_pkg.__all__


def test_init_direct_imports_when_modules_exist() -> None:
    for symbol, submod in _EXPECTED_LAZY_EXPORTS.items():
        fqmn = f"fractalpus.smartscripts.{submod}"
        if importlib.util.find_spec(fqmn) is None:
            continue
        exported = getattr(smartscripts_pkg, symbol)
        assert exported is not None
