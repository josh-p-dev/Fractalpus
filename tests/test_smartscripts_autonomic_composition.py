"""Real behavioral test suite for autonomic SmartScripts composition.

Covers:
1. Port graph linear-chain solver (`A -> B -> C`) with timing check.
2. Port graph parallel `fanout -> join` DAG discovery (`A -> [B, C] -> D`).
3. Cycle prevention, subtype/generic port compatibility, and legacy inference.
4. End-to-end `composer_runtime` execution (`pipe`, `fanout`/`join`, `when:`)
   with real Python callables and verified typed data handoffs.
5. Fail-closed errors (`PortTypeMismatchError`, `MissingRequiredPortError`,
   `UnknownPackError`).
6. Safe AST-based `when:` expression evaluation and injection rejection.
7. `auto_composer` honest offline provenance, live-catalog S0 planning, and
   consent-gated crystallize/load roundtrip with overwrite protection.
8. `autonomic_compose_hook.suggest_composition` multi-step detection, chatter
   rejection, and fail-open safety.
9. CLI end-to-end invocation via `fractalpus.cli.main(["compose", ...])`.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus import cli as fractalpus_cli
from fractalpus.smartscripts.auto_composer import (
    compose_goal,
    crystallize_composition,
    load_crystallized_composition,
)
from fractalpus.smartscripts.autonomic_compose_hook import suggest_composition
from fractalpus.smartscripts.composer_runtime import (
    MissingRequiredPortError,
    PortTypeMismatchError,
    UnknownPackError,
    UnsafeConditionError,
    evaluate_when,
    execute_composition,
)
from fractalpus.smartscripts.port_graph import (
    PackPortNode,
    PortSpec,
    find_composition_paths,
    infer_ports_for_pack,
    is_port_compatible,
    register_port_subtype,
)


def _make_pack(
    pack_id: str,
    *,
    consumes: tuple[tuple[str, str, bool], ...] = (),
    produces: tuple[tuple[str, str, bool], ...] = (),
    cost_usd: float = 0.0,
    latency_ms: float = 10.0,
) -> PackPortNode:
    """Build an explicit PackPortNode for deterministic graph tests."""
    return PackPortNode(
        pack_id=pack_id,
        name=pack_id,
        category="test",
        description=f"Test pack {pack_id}",
        tags=("test",),
        consumes=tuple(PortSpec(port=p, schema_type=t, required=r) for p, t, r in consumes),
        produces=tuple(PortSpec(port=p, schema_type=t, required=r) for p, t, r in produces),
        cost_tier="s0_deterministic",
        estimated_cost_usd=cost_usd,
        estimated_latency_ms=latency_ms,
        source="extra",
        inferred_ports=False,
    )


# ---------------------------------------------------------------------------
# 1. Port graph solver: 3-pack linear chain (A -> B -> C)
# ---------------------------------------------------------------------------


def test_port_graph_discovers_linear_chain_fast() -> None:
    catalog = [
        _make_pack(
            "pack-a",
            produces=(("raw_data", "RawEvents", True),),
            latency_ms=10.0,
        ),
        _make_pack(
            "pack-b",
            consumes=(("raw_data", "RawEvents", True),),
            produces=(("normalized", "NormalizedEvents", True),),
            latency_ms=20.0,
        ),
        _make_pack(
            "pack-c",
            consumes=(("normalized", "NormalizedEvents", True),),
            produces=(("summary", "FinalSummary", True),),
            latency_ms=30.0,
        ),
    ]

    started = time.perf_counter()
    plans = find_composition_paths(["FinalSummary"], catalog=catalog)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    print(f"linear_chain solve_ms={plans[0].solve_ms:.3f} wall_ms={elapsed_ms:.3f}")

    assert plans, "Expected at least one composition plan for FinalSummary"
    plan = plans[0]
    assert plan.solve_ms < 50.0
    assert plan.unsatisfied_outputs == []
    assert plan.strategy == "linear_chain"
    assert [n.pack_id for n in plan.nodes] == ["pack-a", "pack-b", "pack-c"]
    assert plan.layers == [["pack-a"], ["pack-b"], ["pack-c"]]

    edge_pairs = {(e.from_node, e.from_port, e.to_node, e.to_port) for e in plan.edges}
    assert ("pack-a", "raw_data", "pack-b", "raw_data") in edge_pairs
    assert ("pack-b", "normalized", "pack-c", "normalized") in edge_pairs
    assert plan.estimated_latency_ms == pytest.approx(60.0)


# ---------------------------------------------------------------------------
# 2. Port graph solver: parallel fanout -> join DAG
# ---------------------------------------------------------------------------


def test_port_graph_discovers_parallel_fanout_join_dag() -> None:
    catalog = [
        _make_pack(
            "pack-a",
            produces=(("seed", "SeedPayload", True),),
            latency_ms=10.0,
        ),
        _make_pack(
            "pack-b",
            consumes=(("seed", "SeedPayload", True),),
            produces=(("left", "LeftAnalysis", True),),
            latency_ms=40.0,
        ),
        _make_pack(
            "pack-c",
            consumes=(("seed", "SeedPayload", True),),
            produces=(("right", "RightAnalysis", True),),
            latency_ms=35.0,
        ),
        _make_pack(
            "pack-d",
            consumes=(
                ("left", "LeftAnalysis", True),
                ("right", "RightAnalysis", True),
            ),
            produces=(("joined", "CombinedReport", True),),
            latency_ms=15.0,
        ),
    ]

    plans = find_composition_paths(["CombinedReport"], catalog=catalog)
    assert plans, "Expected a fanout -> join plan for CombinedReport"
    plan = plans[0]

    assert plan.unsatisfied_outputs == []
    assert plan.strategy == "parallel_dag"
    assert plan.layers == [["pack-a"], ["pack-b", "pack-c"], ["pack-d"]]
    assert plan.estimated_latency_ms == pytest.approx(65.0)  # 10 + max(40, 35) + 15

    edge_pairs = {(e.from_node, e.to_node) for e in plan.edges}
    assert ("pack-a", "pack-b") in edge_pairs
    assert ("pack-a", "pack-c") in edge_pairs
    assert ("pack-b", "pack-d") in edge_pairs
    assert ("pack-c", "pack-d") in edge_pairs


# ---------------------------------------------------------------------------
# 3. Cycle prevention, subtype/generic compatibility, legacy inference
# ---------------------------------------------------------------------------


def test_cycle_prevention_subtypes_and_legacy_inference() -> None:
    # Cycle: alpha -> beta -> alpha should never hang or produce cyclic layers.
    cyclic_catalog = [
        _make_pack(
            "alpha",
            consumes=(("b_out", "BetaType", True),),
            produces=(("a_out", "AlphaType", True),),
        ),
        _make_pack(
            "beta",
            consumes=(("a_out", "AlphaType", True),),
            produces=(("b_out", "BetaType", True),),
        ),
    ]
    plans = find_composition_paths(["AlphaType"], catalog=cyclic_catalog, max_depth=4)
    for plan in plans:
        layer_index = {
            nid: idx for idx, layer in enumerate(plan.layers) for nid in layer
        }
        for edge in plan.edges:
            if edge.from_node in layer_index and edge.to_node in layer_index:
                assert layer_index[edge.from_node] < layer_index[edge.to_node]

    # Subtype / generic port compatibility.
    register_port_subtype("CustomDiffMetric", "GitDiff")
    assert is_port_compatible("CustomDiffMetric", "GitDiff") is True
    assert is_port_compatible("CustomDiffMetric", "JsonObject") is True
    assert is_port_compatible("CustomDiffMetric", "Any") is True
    assert is_port_compatible("Text", "Any") is True
    assert is_port_compatible("Text", "JsonObject") is False
    assert is_port_compatible("AudioTrack", "GitDiff") is False

    # Legacy pack metadata inference (no explicit consumes/produces).
    legacy_pack: dict[str, Any] = {
        "id": "legacy-security-audit",
        "name": "Legacy Security Audit",
        "category": "security",
        "description": "Scan repository dependencies for vulnerabilities and emit markdown summary.",
        "tags": ["audit", "security", "report"],
    }
    consumes, produces, inferred = infer_ports_for_pack(legacy_pack)
    assert inferred is True
    assert len(produces) >= 1
    produced_types = {p.schema_type for p in produces}
    assert "SecurityReport" in produced_types
    assert consumes, "Expected inferred optional input ports for repository security audit"


# ---------------------------------------------------------------------------
# 4. composer_runtime end-to-end pipe + fanout/join + when: with real callables
# ---------------------------------------------------------------------------


def test_composer_runtime_executes_pipe_fanout_join_and_when() -> None:
    # Part A: sequential pipe with real data transformations.
    pipe_registry = {
        "extract": {
            "consumes": [{"port": "text", "schema_type": "Text", "required": True}],
            "produces": [{"port": "tokens", "schema_type": "JsonObject", "required": True}],
            "handler": lambda inputs: {"tokens": [w.lower() for w in inputs["text"].split()]},
        },
        "score": {
            "consumes": [{"port": "tokens", "schema_type": "JsonObject", "required": True}],
            "produces": [{"port": "report", "schema_type": "JsonObject", "required": True}],
            "handler": lambda inputs: {
                "report": {"count": len(inputs["tokens"]), "words": inputs["tokens"]}
            },
        },
    }
    pipe_receipt = execute_composition(
        {
            "pipe": [
                {"id": "step_extract", "pack_id": "extract"},
                {"id": "step_score", "pack_id": "score"},
            ]
        },
        initial_inputs={"text": "Fractalpus Composes Graphs"},
        pack_registry=pipe_registry,
    )
    assert pipe_receipt.ok is True
    assert pipe_receipt.strategy == "pipe"
    assert pipe_receipt.final_outputs["report"] == {
        "count": 3,
        "words": ["fractalpus", "composes", "graphs"],
    }
    assert [r.status for r in pipe_receipt.node_receipts] == ["ok", "ok"]

    # Part B: concurrent fanout -> join with AST-safe `when:` branching.
    lock = threading.Lock()
    executed_branches: list[str] = []

    def _upper_branch(inputs: dict[str, Any]) -> dict[str, Any]:
        with lock:
            executed_branches.append("upper")
        return {"upper_text": str(inputs["payload"]).upper()}

    def _length_branch(inputs: dict[str, Any]) -> dict[str, Any]:
        with lock:
            executed_branches.append("length")
        return {"char_count": len(str(inputs["payload"]))}

    def _skipped_branch(_inputs: dict[str, Any]) -> dict[str, Any]:
        with lock:
            executed_branches.append("skipped")
        return {"should_not_run": True}

    def _join_pack(inputs: dict[str, Any]) -> dict[str, Any]:
        return {
            "summary": f"{inputs['upper_text']}:{inputs['char_count']}",
            "branches": sorted(executed_branches),
        }

    dag_registry = {
        "upper": {
            "consumes": [{"port": "payload", "schema_type": "Text", "required": True}],
            "produces": [{"port": "upper_text", "schema_type": "Text", "required": True}],
            "handler": _upper_branch,
        },
        "length": {
            "consumes": [{"port": "payload", "schema_type": "Text", "required": True}],
            "produces": [{"port": "char_count", "schema_type": "Any", "required": True}],
            "handler": _length_branch,
        },
        "optional_skip": {
            "consumes": [{"port": "payload", "schema_type": "Text", "required": True}],
            "produces": [{"port": "should_not_run", "schema_type": "Any", "required": True}],
            "handler": _skipped_branch,
        },
        "joiner": {
            "consumes": [
                {"port": "upper_text", "schema_type": "Text", "required": True},
                {"port": "char_count", "schema_type": "Any", "required": True},
            ],
            "produces": [{"port": "summary", "schema_type": "Text", "required": True}],
            "handler": _join_pack,
        },
    }

    dag_receipt = execute_composition(
        {
            "fanout": {
                "parallel": [
                    {"id": "b_upper", "pack_id": "upper", "when": "enabled == True"},
                    {"id": "b_length", "pack_id": "length", "when": "priority >= 2"},
                    {"id": "b_skip", "pack_id": "optional_skip", "when": "enabled == False"},
                ],
                "join": {"id": "j_combine", "pack_id": "joiner"},
            }
        },
        initial_inputs={"payload": "hello", "enabled": True, "priority": 3},
        pack_registry=dag_registry,
    )
    assert dag_receipt.ok is True
    assert dag_receipt.strategy == "fanout_join"
    assert sorted(executed_branches) == ["length", "upper"]
    assert dag_receipt.skipped_nodes == ["b_skip"]
    assert dag_receipt.final_outputs["summary"] == "HELLO:5"
    assert dag_receipt.final_outputs["branches"] == ["length", "upper"]


# ---------------------------------------------------------------------------
# 5. composer_runtime fail-closed errors
# ---------------------------------------------------------------------------


def test_composer_runtime_fails_closed_on_type_missing_and_unknown_pack() -> None:
    registry = {
        "audio_src": {
            "consumes": [],
            "produces": [{"port": "clip", "schema_type": "AudioTrack", "required": True}],
            "handler": lambda _inputs: {"clip": "audio-bytes"},
        },
        "diff_consumer": {
            "consumes": [{"port": "diff", "schema_type": "GitDiff", "required": True}],
            "produces": [{"port": "review", "schema_type": "MarkdownBrief", "required": True}],
            "handler": lambda inputs: {"review": str(inputs["diff"])},
        },
    }

    # Incompatible edge type -> PortTypeMismatchError.
    with pytest.raises(PortTypeMismatchError):
        execute_composition(
            {
                "nodes": [
                    {"id": "src", "pack_id": "audio_src"},
                    {"id": "dst", "pack_id": "diff_consumer"},
                ],
                "edges": [
                    {
                        "from_node": "src",
                        "from_port": "clip",
                        "to_node": "dst",
                        "to_port": "diff",
                        "schema_type": "AudioTrack",
                    }
                ],
            },
            pack_registry=registry,
        )

    # Missing required input port -> MissingRequiredPortError.
    with pytest.raises(MissingRequiredPortError):
        execute_composition(
            {"uses": "diff_consumer"},
            initial_inputs={},
            pack_registry=registry,
        )

    # Unknown pack_id -> UnknownPackError.
    with pytest.raises(UnknownPackError):
        execute_composition(
            {"uses": "nonexistent-pack-xyz-999"},
            pack_registry=registry,
        )


# ---------------------------------------------------------------------------
# 6. Safe AST `when:` evaluator
# ---------------------------------------------------------------------------


def test_evaluate_when_allows_safe_and_rejects_unsafe_expressions() -> None:
    ctx = {
        "enabled": True,
        "count": 5,
        "tags": ["alpha", "beta"],
        "meta": {"env": "ci"},
    }
    assert evaluate_when("enabled == True and count > 3", ctx) is True
    assert evaluate_when("'beta' in tags and meta.env == 'ci'", ctx) is True
    assert evaluate_when("count < 2 or not enabled", ctx) is False

    unsafe_expressions = [
        "__import__('os')",
        "eval('1')",
        "a._secret",
        "lambda x: x",
        "[x for x in tags]",
    ]
    for expr in unsafe_expressions:
        with pytest.raises(UnsafeConditionError):
            evaluate_when(expr, {"a": {"_secret": "nope"}, "tags": ["x"]})


# ---------------------------------------------------------------------------
# 7. auto_composer offline provenance, live-catalog planning & crystallization
# ---------------------------------------------------------------------------


def test_auto_composer_offline_provenance_and_crystallize_roundtrip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    # Explicitly disabled S1/S2 over live catalog.
    result = compose_goal(
        "analyze git history and build a visual briefing",
        dry_run=True,
        use_jev=False,
        use_s2=False,
    )
    assert result["ok"] is True
    assert result["dry_run"] is True
    assert result["executed"] is False
    assert result["tier_used"] == "s0"
    assert result["plan"] is not None
    assert len(result["plan"]["nodes"]) >= 1
    assert result["provenance"]["jev_used"] is False
    assert result["provenance"]["s2_used"] is False

    # Even with use_jev=True / use_s2=True, unset env keys must stay honestly offline.
    unkeyed = compose_goal(
        "analyze git history and build a visual briefing",
        dry_run=True,
        use_jev=True,
        use_s2=True,
    )
    assert unkeyed["provenance"]["jev_used"] is False
    assert unkeyed["provenance"]["s2_used"] is False

    # Consent-gated crystallization + load roundtrip + overwrite protection.
    saved_path = crystallize_composition(
        result["plan"],
        "visual-git-brief",
        store_dir=tmp_path,
        description="Test crystallized visual git brief",
    )
    assert saved_path.is_file()
    loaded = load_crystallized_composition("visual-git-brief", store_dir=tmp_path)
    assert loaded["schema_version"] == "smartscript.v2"
    assert loaded["id"] == "visual-git-brief"
    assert len(loaded["steps"]) == len(result["plan"]["nodes"])

    with pytest.raises(FileExistsError):
        crystallize_composition(
            result["plan"],
            "visual-git-brief",
            store_dir=tmp_path,
            overwrite=False,
        )


# ---------------------------------------------------------------------------
# 8. autonomic_compose_hook.suggest_composition
# ---------------------------------------------------------------------------


def test_autonomic_compose_hook_detects_multistep_and_fails_open() -> None:
    catalog = [
        _make_pack(
            "git-collect",
            produces=(("git_state", "GitState", True),),
        ),
        _make_pack(
            "brief-render",
            consumes=(("git_state", "GitState", True),),
            produces=(("brief", "MarkdownBrief", True),),
        ),
        _make_pack(
            "html-publish",
            consumes=(("brief", "MarkdownBrief", True),),
            produces=(("html_artifact", "HtmlArtifact", True),),
        ),
    ]

    suggestion = suggest_composition(
        "analyze git history and build a visual briefing",
        catalog=catalog,
    )
    assert suggestion is not None
    assert suggestion["matched"] is True
    assert suggestion["tier_used"] == "s0"
    assert len(suggestion["pack_ids"]) >= 2
    assert suggestion["solve_ms"] < 50.0

    # Non-composable chatter and empty input return None cleanly.
    assert suggest_composition("", catalog=catalog) is None
    assert suggest_composition("hello", catalog=catalog) is None
    assert suggest_composition("thanks for the help", catalog=catalog) is None

    # Fail-open safety when passed malformed input/catalog.
    assert suggest_composition(None, catalog=catalog) is None  # type: ignore[arg-type]
    assert suggest_composition(
        "analyze git history and build a visual briefing",
        catalog=["not-a-node"],  # type: ignore[list-item]
    ) is None


# ---------------------------------------------------------------------------
# 9. CLI end-to-end: `fractalpus compose ... --dry-run --json --no-jev --no-s2`
# ---------------------------------------------------------------------------


def test_cli_compose_dry_run_json_end_to_end(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    rc = fractalpus_cli.main(
        [
            "compose",
            "analyze git history and build a visual briefing",
            "--dry-run",
            "--json",
            "--no-jev",
            "--no-s2",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0, f"Expected exit code 0, got {rc}; stdout={captured.out!r}; stderr={captured.err!r}"

    payload = json.loads(captured.out)
    assert payload["dry_run"] is True
    assert isinstance(payload.get("plan"), dict)
    assert len(payload["plan"].get("nodes", [])) >= 1
    assert "cost_estimate_usd" in payload
    assert isinstance(payload["cost_estimate_usd"], (int, float))
    assert isinstance(payload.get("provenance"), dict)
    assert payload["provenance"]["jev_used"] is False
    assert payload["provenance"]["s2_used"] is False
