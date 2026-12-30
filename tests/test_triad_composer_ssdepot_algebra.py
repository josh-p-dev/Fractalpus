"""Behavioral test suite for smartscript-depot v0.4.0 Cognitive Algebra delegation.

Covers:
1. Live S0 -> S1 -> S2 Meta-SmartScript lowering via `build_triad_depot_expr`
   and `compile_triad_algebra`, compiling cleanly through
   `smartscript_depot.compile_expr`, and executing via `TriadComposerEngine`
   with `receipt.calls_ssdepot is True` and `receipt.algebra_expr` populated.
2. Round-trip parity between `triad_composer` outputs and `smartscript_depot`
   execution (S0 early-exit, S1 act/hold early-exit, S1 escalate -> S2,
   recursive `sub_smartscript` bindings/namespaces, and fail-closed guards).
3. `auto_composer` Cognitive Algebra lowering (`build_plan_depot_expr`),
   validation (`validate_manifest_via_ssdepot`), execution
   (`execute_plan_via_ssdepot`), `compose_goal(..., execute=True)`,
   `compose_multimodal_s0_s1_s2_dag(...)`, and crystallize/load roundtrip.
4. Graceful sterile fallback when `smartscript_depot` (and
   `fractalpus.bridges.ssdepot_v040_adapter`) is simulated absent via
   `monkeypatch.setitem(sys.modules, ..., None)`: zero `ImportError`,
   `calls_ssdepot is False`, and full functional parity.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_HAS_SSDEPOT = importlib.util.find_spec("smartscript_depot") is not None
_requires_ssdepot = pytest.mark.skipif(
    not _HAS_SSDEPOT,
    reason="optional smartscript-depot not installed",
)

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
)
from fractalpus.smartscripts.auto_composer import (
    build_plan_depot_expr,
    compose_goal,
    compose_multimodal_s0_s1_s2_dag,
    crystallize_composition,
    execute_plan_via_ssdepot,
    load_crystallized_composition,
    validate_manifest_via_ssdepot,
)
from fractalpus.smartscripts.port_graph import (
    CompositionPlan,
    CompositionPlanNode,
    PortEdge,
)
from fractalpus.smartscripts.triad_composer import (
    TriadCascadeReceipt,
    TriadComposerEngine,
    TriadCycleError,
    TriadDepthError,
    TriadIntegrityError,
    TriadPackNotFoundError,
    build_triad_depot_expr,
    compile_triad_algebra,
    compute_file_sha256,
    execute_triad_smartscript,
    is_ssdepot_available,
)


def _write_pack(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


class _RecordingS2Client:
    """Minimal recording S2 client stub."""

    def __init__(self, response_text: str = '{"summary": "s2_resolved", "plan": []}') -> None:
        self.calls: list[dict[str, Any]] = []
        self.response_text = response_text

    def complete(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"args": args, "kwargs": dict(kwargs)})
        return {
            "model": kwargs.get("model", OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL),
            "content": self.response_text,
            "usage": {"prompt_tokens": 12, "completion_tokens": 8},
        }

    def chat(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.complete(*args, **kwargs)

    def __call__(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.complete(*args, **kwargs)


def _build_nested_triad_packs(tmp_path: Path) -> tuple[Path, Path, Path, dict[str, Any]]:
    """Create a parent meta-pack referencing two real child .smartscript.json packs."""
    child_parse = _write_pack(
        tmp_path / "child_parse.smartscript.json",
        {
            "schema_version": "smartscript.v2",
            "id": "child-parse-v1",
            "name": "Child Parse",
            "steps": [
                {
                    "id": "parse_step",
                    "tier": "S0",
                    "kind": "python_callable",
                    "callable": "parse_input",
                    "input_bindings": {"text": "inputs.text"},
                    "output_namespace": "parsed",
                }
            ],
        },
    )
    child_classify = _write_pack(
        tmp_path / "child_classify.smartscript.json",
        {
            "schema_version": "smartscript.v2",
            "id": "child-classify-v1",
            "name": "Child Classify",
            "steps": [
                {
                    "id": "classify_step",
                    "tier": "S0",
                    "kind": "python_callable",
                    "callable": "classify_parsed",
                    "input_bindings": {
                        "ambiguous": "inputs.ambiguous",
                        "label": "inputs.label",
                    },
                    "output_namespace": "classification",
                }
            ],
        },
    )
    parse_sha = compute_file_sha256(child_parse)
    classify_sha = compute_file_sha256(child_classify)
    parent_manifest: dict[str, Any] = {
        "schema_version": "smartscript.v2",
        "id": "parent-meta-v1",
        "name": "Parent Meta Triad Pack",
        "triad_meta": {
            "early_exit_enabled": True,
            "s1_model": HOSTED_JEV_MODEL_ID,
            "s2_model": OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
        },
        "steps": [
            {
                "id": "run_child_parse",
                "tier": "S0",
                "kind": "sub_smartscript",
                "sub_smartscript": "child-parse-v1",
                "expected_sha256": parse_sha,
                "input_bindings": {"text": "inputs.text"},
                "output_namespace": "parse_out",
            },
            {
                "id": "run_child_classify",
                "tier": "S0",
                "kind": "sub_smartscript",
                "sub_smartscript": "child-classify-v1",
                "expected_sha256": classify_sha,
                "input_bindings": {
                    "ambiguous": "inputs.ambiguous",
                    "label": "parse_out.label",
                },
                "output_namespace": "classify_out",
            },
            {
                "id": "s1_gate",
                "tier": "S1",
                "kind": "jev_s1_gate",
                "output_namespace": "s1_out",
            },
            {
                "id": "s2_reason",
                "tier": "S2",
                "kind": "s2_escalate",
                "output_namespace": "s2_out",
            },
        ],
    }
    parent = _write_pack(tmp_path / "parent_meta.smartscript.json", parent_manifest)
    return parent, child_parse, child_classify, parent_manifest


def _sample_callables() -> dict[str, Any]:
    return {
        "parse_input": lambda inputs: {"label": str(inputs.get("text", "")).strip().lower()},
        "classify_parsed": lambda inputs: {
            "label": inputs.get("label", ""),
            "ambiguous": bool(inputs.get("ambiguous", False)),
            "needs_s1": bool(inputs.get("ambiguous", False)),
        },
    }


def _make_port_node(
    pack_id: str,
    *,
    layer: int = 0,
    consumes: tuple[tuple[str, str, bool], ...] = (),
    produces: tuple[tuple[str, str, bool], ...] = (),
    input_bindings: dict[str, Any] | None = None,
) -> CompositionPlanNode:
    return CompositionPlanNode(
        node_id=pack_id,
        pack_id=pack_id,
        layer=layer,
        consumes=[{"port": p, "schema_type": t, "required": r} for p, t, r in consumes],
        produces=[{"port": p, "schema_type": t, "required": r} for p, t, r in produces],
        input_bindings=dict(input_bindings or {}),
        cost_tier="s0_deterministic",
        estimated_cost_usd=0.0,
        estimated_latency_ms=5.0,
    )


def _sequential_plan() -> CompositionPlan:
    return CompositionPlan(
        plan_id="seq-test-plan",
        available_inputs={},
        nodes=[
            _make_port_node("pack-a", produces=(("raw", "RawText", True),)),
            _make_port_node(
                "pack-b",
                consumes=(("raw", "RawText", True),),
                produces=(("out", "Summary", True),),
            ),
        ],
        edges=[
            PortEdge(
                from_node="pack-a",
                from_port="raw",
                to_node="pack-b",
                to_port="raw",
                schema_type="RawText",
            )
        ],
        layers=[["pack-a"], ["pack-b"]],
        goal_outputs=["Summary"],
        unsatisfied_outputs=[],
        strategy="linear_chain",
        estimated_cost_usd=0.0,
        estimated_latency_ms=10.0,
        solve_ms=1.0,
    )


def _parallel_plan() -> CompositionPlan:
    return CompositionPlan(
        plan_id="par-test-plan",
        available_inputs={"seed": "str"},
        nodes=[
            _make_port_node("pack-src", produces=(("events", "Events", True),)),
            _make_port_node(
                "pack-branch-1",
                consumes=(("events", "Events", True),),
                produces=(("b1", "BranchOne", True),),
            ),
            _make_port_node(
                "pack-branch-2",
                consumes=(("events", "Events", True),),
                produces=(("b2", "BranchTwo", True),),
            ),
            _make_port_node(
                "pack-join",
                consumes=(("b1", "BranchOne", True), ("b2", "BranchTwo", True)),
                produces=(("final", "FinalReport", True),),
            ),
        ],
        edges=[
            PortEdge(
                from_node="pack-src",
                from_port="events",
                to_node="pack-branch-1",
                to_port="events",
                schema_type="Events",
            ),
            PortEdge(
                from_node="pack-src",
                from_port="events",
                to_node="pack-branch-2",
                to_port="events",
                schema_type="Events",
            ),
            PortEdge(
                from_node="pack-branch-1",
                from_port="b1",
                to_node="pack-join",
                to_port="b1",
                schema_type="BranchOne",
            ),
            PortEdge(
                from_node="pack-branch-2",
                from_port="b2",
                to_node="pack-join",
                to_port="b2",
                schema_type="BranchTwo",
            ),
        ],
        layers=[["pack-src"], ["pack-branch-1", "pack-branch-2"], ["pack-join"]],
        goal_outputs=["FinalReport"],
        unsatisfied_outputs=[],
        strategy="fanout_join",
        estimated_cost_usd=0.0,
        estimated_latency_ms=20.0,
        solve_ms=1.5,
    )


def _simulate_ssdepot_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "smartscript_depot", None)
    monkeypatch.setitem(sys.modules, "fractalpus.bridges.ssdepot_v040_adapter", None)


# ---------------------------------------------------------------------------
# 1. Live S0 -> S1 -> S2 lowering & compilation via smartscript_depot
# ---------------------------------------------------------------------------


@_requires_ssdepot
def test_is_ssdepot_available_live() -> None:
    assert is_ssdepot_available() is True


@_requires_ssdepot
def test_build_and_compile_triad_algebra_live(tmp_path: Path) -> None:
    import smartscript_depot

    _, _, _, manifest = _build_nested_triad_packs(tmp_path)

    expr = build_triad_depot_expr(manifest, include_fence=True)
    assert isinstance(expr, dict)
    assert "op" in expr
    compiled = smartscript_depot.compile_expr(expr)
    assert compiled is not None

    bundle = compile_triad_algebra(manifest, include_fence=True)
    assert bundle["calls_ssdepot"] is True
    assert isinstance(bundle["expr"], dict)
    assert bundle["compiled_comb"] is not None
    assert bundle["dag_manifest"] is not None


# ---------------------------------------------------------------------------
# 2. Round-trip parity: triad_composer <-> smartscript_depot
# ---------------------------------------------------------------------------


@_requires_ssdepot
def test_triad_s0_early_exit_calls_ssdepot(tmp_path: Path) -> None:
    parent, _, _, _ = _build_nested_triad_packs(tmp_path)
    jev_calls = 0

    def _jev(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal jev_calls
        jev_calls += 1
        return {"tri_state": "act", "confidence": 0.99}

    s2 = _RecordingS2Client()
    receipt = execute_triad_smartscript(
        parent,
        inputs={"text": "  Verify Tests  ", "ambiguous": False},
        pack_dirs=[tmp_path],
        require_sha256=False,
        jev_ask_fn=_jev,
        s2_client=s2,
        python_callables=_sample_callables(),
    )

    assert isinstance(receipt, TriadCascadeReceipt)
    assert receipt.calls_ssdepot is True
    assert isinstance(receipt.algebra_expr, dict)
    assert receipt.s0_used is True
    assert receipt.s1_used is False
    assert receipt.s2_used is False
    assert receipt.early_exit_tier == "S0"
    assert jev_calls == 0
    assert s2.calls == []
    assert receipt.sha256_verified is True

    d = receipt.to_dict()
    assert d["calls_ssdepot"] is True
    assert isinstance(d["algebra_expr"], dict)


@_requires_ssdepot
@pytest.mark.parametrize("tri_state", ["act", "hold"])
def test_triad_s1_early_exit_calls_ssdepot(tmp_path: Path, tri_state: str) -> None:
    parent, _, _, _ = _build_nested_triad_packs(tmp_path)
    s2 = _RecordingS2Client()

    receipt = execute_triad_smartscript(
        parent,
        inputs={"text": "ambiguous check", "ambiguous": True},
        pack_dirs=[tmp_path],
        require_sha256=False,
        jev_ask_fn=lambda *_a, **_k: {"tri_state": tri_state, "confidence": 0.91},
        s2_client=s2,
        python_callables=_sample_callables(),
    )

    assert receipt.calls_ssdepot is True
    assert isinstance(receipt.algebra_expr, dict)
    assert receipt.s0_used is True
    assert receipt.s1_used is True
    assert receipt.s2_used is False
    assert receipt.s1_tri_state == tri_state
    assert receipt.early_exit_tier == "S1"
    assert s2.calls == []


@_requires_ssdepot
def test_triad_s1_escalate_triggers_s2_with_ssdepot(tmp_path: Path) -> None:
    parent, _, _, _ = _build_nested_triad_packs(tmp_path)
    s2 = _RecordingS2Client()

    receipt = execute_triad_smartscript(
        parent,
        inputs={"text": "deep reasoning", "ambiguous": True},
        pack_dirs=[tmp_path],
        require_sha256=False,
        jev_ask_fn=lambda *_a, **_k: {"tri_state": "escalate", "confidence": 0.42},
        s2_client=s2,
        python_callables=_sample_callables(),
    )

    assert receipt.calls_ssdepot is True
    assert isinstance(receipt.algebra_expr, dict)
    assert receipt.s0_used is True
    assert receipt.s1_used is True
    assert receipt.s2_used is True
    assert receipt.s1_tri_state == "escalate"
    assert receipt.early_exit_tier == "S2"
    assert len(s2.calls) >= 1


def test_triad_fail_closed_guards_under_ssdepot(tmp_path: Path) -> None:
    # Cycle guard
    cycle_a = _write_pack(
        tmp_path / "c_a.smartscript.json",
        {
            "schema_version": "smartscript.v2",
            "id": "c-a",
            "steps": [{"id": "s", "tier": "S0", "kind": "sub_smartscript", "sub_smartscript": "c-b"}],
        },
    )
    _write_pack(
        tmp_path / "c_b.smartscript.json",
        {
            "schema_version": "smartscript.v2",
            "id": "c-b",
            "steps": [{"id": "s", "tier": "S0", "kind": "sub_smartscript", "sub_smartscript": "c-a"}],
        },
    )
    with pytest.raises(TriadCycleError):
        TriadComposerEngine(pack_dirs=[tmp_path]).execute(cycle_a)

    # Depth guard
    for i in range(4):
        steps = (
            [{"id": "s", "tier": "S0", "kind": "sub_smartscript", "sub_smartscript": f"d-{i + 1}"}]
            if i < 3
            else []
        )
        _write_pack(
            tmp_path / f"d_{i}.smartscript.json",
            {"schema_version": "smartscript.v2", "id": f"d-{i}", "steps": steps},
        )
    with pytest.raises(TriadDepthError):
        TriadComposerEngine(pack_dirs=[tmp_path], max_depth=1).execute("d-0")

    # SHA-256 mismatch guard
    _write_pack(
        tmp_path / "child_ok.smartscript.json",
        {"schema_version": "smartscript.v2", "id": "child-ok", "steps": []},
    )
    tampered_parent = _write_pack(
        tmp_path / "tampered.smartscript.json",
        {
            "schema_version": "smartscript.v2",
            "id": "tampered-parent",
            "steps": [
                {
                    "id": "call",
                    "tier": "S0",
                    "kind": "sub_smartscript",
                    "sub_smartscript": "child-ok",
                    "expected_sha256": "0" * 64,
                }
            ],
        },
    )
    with pytest.raises(TriadIntegrityError):
        TriadComposerEngine(pack_dirs=[tmp_path], require_sha256=True).execute(tampered_parent)

    # Missing pack guard
    with pytest.raises(TriadPackNotFoundError):
        TriadComposerEngine(pack_dirs=[tmp_path]).execute("does-not-exist-pack")


# ---------------------------------------------------------------------------
# 3. auto_composer Cognitive Algebra lowering, validation & execution
# ---------------------------------------------------------------------------


@_requires_ssdepot
def test_build_plan_depot_expr_sequential_and_parallel() -> None:
    import smartscript_depot

    seq_expr = build_plan_depot_expr(_sequential_plan())
    assert seq_expr["op"] == "pipe"
    assert smartscript_depot.compile_expr(seq_expr) is not None

    par_expr = build_plan_depot_expr(_parallel_plan())
    assert par_expr["op"] == "pipe"
    assert any(step.get("op") == "fanout" for step in par_expr.get("steps", []))
    assert smartscript_depot.compile_expr(par_expr) is not None


@_requires_ssdepot
def test_validate_manifest_via_ssdepot_live() -> None:
    expr = build_plan_depot_expr(_sequential_plan())
    manifest = {
        "schema_version": "smartscript.v2",
        "plan_id": "test-validate-live",
        "nodes": [
            {"id": "n1", "kind": "pack", "depends_on": [], "spec": {"pack_id": "pack-a"}},
            {"id": "n2", "kind": "pack", "depends_on": ["n1"], "spec": {"pack_id": "pack-b"}},
        ],
        "expr": expr,
    }
    res = validate_manifest_via_ssdepot(manifest)
    assert res["calls_ssdepot"] is True
    assert isinstance(res["ok"], bool)
    assert isinstance(res["errors"], list)


@_requires_ssdepot
def test_execute_plan_via_ssdepot_live() -> None:
    plan = _parallel_plan()
    registry = {
        "pack-src": lambda inputs: {"events": [inputs.get("seed", "x")]},
        "pack-branch-1": lambda inputs: {"b1": f"b1:{inputs.get('events')}"},
        "pack-branch-2": lambda inputs: {"b2": f"b2:{inputs.get('events')}"},
        "pack-join": lambda inputs: {"final": f"{inputs.get('b1')}|{inputs.get('b2')}"},
    }
    res = execute_plan_via_ssdepot(plan, pack_registry=registry, initial_inputs={"seed": "go"})
    assert res["calls_ssdepot"] is True
    assert res["ok"] is True


@_requires_ssdepot
def test_compose_goal_execute_attaches_ssdepot_provenance() -> None:
    res = compose_goal(
        "verify unit tests and prepare PR merge",
        execute=True,
        use_s2=False,
    )
    assert res["provenance"]["calls_ssdepot"] is True
    assert isinstance(res.get("algebra_expr"), dict)
    if res.get("execution_receipt") is not None:
        assert res["execution_receipt"]["calls_ssdepot"] is True


@_requires_ssdepot
def test_compose_multimodal_dag_embeds_expr_and_validates() -> None:
    import smartscript_depot

    res = compose_multimodal_s0_s1_s2_dag(
        "click export button and verify dialog",
        offline=True,
    )
    assert res["calls_ssdepot"] is True
    assert res["validation"]["calls_ssdepot"] is True
    assert isinstance(res["manifest"].get("expr"), dict)
    assert smartscript_depot.compile_expr(res["manifest"]["expr"]) is not None


@_requires_ssdepot
def test_crystallize_and_load_preserves_expr(tmp_path: Path) -> None:
    import smartscript_depot

    plan = _sequential_plan()
    crystallize_composition(
        plan,
        "seq-algebra-demo",
        store_dir=tmp_path,
        overwrite=True,
    )
    loaded = load_crystallized_composition("seq-algebra-demo", store_dir=tmp_path)
    assert isinstance(loaded.get("expr"), dict)
    assert smartscript_depot.compile_expr(loaded["expr"]) is not None


# ---------------------------------------------------------------------------
# 4. Graceful sterile fallback when smartscript_depot is absent
# ---------------------------------------------------------------------------


def test_sterile_fallback_when_ssdepot_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent, _, _, _ = _build_nested_triad_packs(tmp_path)
    _simulate_ssdepot_absent(monkeypatch)

    assert is_ssdepot_available() is False

    # TriadComposerEngine still executes with full functional parity
    receipt = TriadComposerEngine(
        pack_dirs=[tmp_path],
        require_sha256=False,
        python_callables=_sample_callables(),
    ).execute(
        parent,
        inputs={"text": "fallback test", "ambiguous": False},
    )
    assert receipt.calls_ssdepot is False
    assert receipt.s0_used is True
    assert receipt.early_exit_tier == "S0"

    # auto_composer helpers still succeed with calls_ssdepot=False
    plan = _sequential_plan()
    val_res = validate_manifest_via_ssdepot(
        {
            "schema_version": "smartscript.v2",
            "plan_id": "sterile-val",
            "nodes": [{"id": "n1", "kind": "pack", "depends_on": []}],
        }
    )
    assert val_res["calls_ssdepot"] is False

    exec_res = execute_plan_via_ssdepot(
        plan,
        pack_registry={
            "pack-a": lambda inputs: {"raw": "ok"},
            "pack-b": lambda inputs: {"out": "done"},
        },
    )
    assert exec_res["calls_ssdepot"] is False

    goal_res = compose_goal("verify unit tests", execute=False, use_s2=False)
    assert goal_res["provenance"]["calls_ssdepot"] is False

    mm_res = compose_multimodal_s0_s1_s2_dag(
        "click export button",
        offline=True,
    )
    assert mm_res["calls_ssdepot"] is False
    assert mm_res["validation"]["calls_ssdepot"] is False
