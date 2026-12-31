"""Hardening tests for SmartScript v2 compiler and miner determinism."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.smartscripts._primitives import CompilationGateError
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    generate_script_source,
    validate_step_safety,
)
from fractalpus.smartscripts.miner import (
    MOTIFS_FILENAME,
    _compute_behavior_freedom,
    compile_motif_to_store,
    mine_traces,
)


def _valid_step_dict(step_index: int = 0, **overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "step_index": step_index,
        "step_kind": "shell",
        "modality": "cli",
        "action": "run_check",
        "params": {"argv": ["python", "--version"]},
        "expected_exit_code": 0,
        "timeout_s": 30.0,
        "retry_max": 0,
        "retry_backoff_s": 0.25,
        "avg_latency_ms": 10.0,
        "avg_tokens_used": 0,
    }
    base.update(overrides)
    return base


def _valid_manifest_dict(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "skill_id": "demo-skill",
        "workflow_name": "demo_workflow",
        "version": 1,
        "steps": [_valid_step_dict(0)],
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Compiler tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("missing_key", ["step_index", "step_kind", "modality", "action"])
def test_step_from_dict_rejects_missing_required_fields(missing_key: str) -> None:
    data = _valid_step_dict()
    del data[missing_key]
    with pytest.raises(ValueError, match=missing_key):
        SmartScriptStep.from_dict(data)


@pytest.mark.parametrize("bad_index", [True, False, -1, "0", 1.5])
def test_step_from_dict_rejects_invalid_step_index(bad_index: object) -> None:
    with pytest.raises(ValueError, match="step_index"):
        SmartScriptStep.from_dict(_valid_step_dict(step_index=bad_index))


@pytest.mark.parametrize("field", ["timeout_s", "retry_backoff_s", "avg_latency_ms"])
@pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf])
def test_step_from_dict_rejects_non_finite_floats(field: str, bad_val: float) -> None:
    with pytest.raises(ValueError, match=field):
        SmartScriptStep.from_dict(_valid_step_dict(**{field: bad_val}))


@pytest.mark.parametrize("missing_key", ["skill_id", "workflow_name", "version"])
def test_manifest_from_dict_rejects_missing_required_fields(missing_key: str) -> None:
    data = _valid_manifest_dict()
    del data[missing_key]
    with pytest.raises(ValueError, match=missing_key):
        SmartScriptManifest.from_dict(data)


@pytest.mark.parametrize("bad_version", [0, -2, True, False, "1"])
def test_manifest_from_dict_rejects_invalid_version(bad_version: object) -> None:
    with pytest.raises(ValueError, match="version"):
        SmartScriptManifest.from_dict(_valid_manifest_dict(version=bad_version))


def test_manifest_from_dict_rejects_duplicate_step_index() -> None:
    data = _valid_manifest_dict(steps=[_valid_step_dict(0), _valid_step_dict(0)])
    with pytest.raises(ValueError, match="duplicate step_index"):
        SmartScriptManifest.from_dict(data)


@pytest.mark.parametrize("bad_timeout", [math.nan, math.inf, -math.inf, 0.0, -5.0])
def test_validate_step_safety_rejects_invalid_timeout(bad_timeout: float) -> None:
    step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="run",
        params={"argv": ["python", "--version"]},
        timeout_s=bad_timeout,
    )
    ok, reason = validate_step_safety(step)
    assert not ok
    assert "timeout_s" in reason


def test_generate_script_source_rejects_duplicate_step_index() -> None:
    manifest = SmartScriptManifest(
        skill_id="dup-skill",
        workflow_name="dup",
        version=1,
        steps=[
            SmartScriptStep.from_dict(_valid_step_dict(0)),
            SmartScriptStep.from_dict(_valid_step_dict(0)),
        ],
    )
    with pytest.raises(CompilationGateError, match="Duplicate step_index"):
        generate_script_source(manifest)


def test_manifest_to_dict_and_sha256_deterministic_for_input_patterns() -> None:
    m1 = SmartScriptManifest(
        skill_id="det-skill",
        workflow_name="det",
        version=1,
        input_patterns={"z_key": ".*", "a_key": "[0-9]+", "m_key": "abc"},
        steps=[SmartScriptStep.from_dict(_valid_step_dict(0))],
    )
    m2 = SmartScriptManifest(
        skill_id="det-skill",
        workflow_name="det",
        version=1,
        input_patterns={"m_key": "abc", "z_key": ".*", "a_key": "[0-9]+"},
        steps=[SmartScriptStep.from_dict(_valid_step_dict(0))],
    )
    d1 = m1.to_dict()
    d2 = m2.to_dict()
    assert list(d1["input_patterns"]) == sorted(d1["input_patterns"])
    assert list(d2["input_patterns"]) == sorted(d2["input_patterns"])
    assert json.dumps(d1) == json.dumps(d2)
    assert m1.compute_sha256() == m2.compute_sha256()


# ---------------------------------------------------------------------------
# Miner tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_support", [0, -1, True, False, 1.5])
def test_mine_traces_rejects_invalid_min_support(tmp_path: Path, bad_support: object) -> None:
    traces = tmp_path / "traces.jsonl"
    traces.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="min_support"):
        mine_traces(traces, min_support=bad_support)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, -0.01, 1.01, True])
def test_mine_traces_rejects_invalid_min_success(tmp_path: Path, bad_val: object) -> None:
    traces = tmp_path / "traces.jsonl"
    traces.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="min_success"):
        mine_traces(traces, min_success=bad_val)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, -0.01, 1.01, False])
def test_mine_traces_rejects_invalid_max_freedom(tmp_path: Path, bad_val: object) -> None:
    traces = tmp_path / "traces.jsonl"
    traces.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="max_freedom"):
        mine_traces(traces, max_freedom=bad_val)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf])
def test_compute_behavior_freedom_rejects_non_finite(bad_val: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        _compute_behavior_freedom(bad_val)


def test_mine_traces_deterministic_across_session_order(tmp_path: Path) -> None:
    def _session_events(session_id: str) -> list[dict[str, object]]:
        return [
            {
                "schema_version": "2.0",
                "session_id": session_id,
                "tool_name": "read_file",
                "command_skeleton": "read_file target",
                "exit_code": 0,
            },
            {
                "schema_version": "2.0",
                "session_id": session_id,
                "tool_name": "grep_search",
                "command_skeleton": "grep_search pattern",
                "exit_code": 0,
            },
        ]

    order_a = _session_events("sess-a") + _session_events("sess-b") + _session_events("sess-c")
    order_b = _session_events("sess-c") + _session_events("sess-a") + _session_events("sess-b")

    traces_a = tmp_path / "a.jsonl"
    traces_b = tmp_path / "b.jsonl"
    traces_a.write_text("\n".join(json.dumps(e) for e in order_a) + "\n", encoding="utf-8")
    traces_b.write_text("\n".join(json.dumps(e) for e in order_b) + "\n", encoding="utf-8")

    res_a = mine_traces(traces_a, min_support=3, min_success=0.8, max_freedom=0.5, no_jev=True)
    res_b = mine_traces(traces_b, min_support=3, min_success=0.8, max_freedom=0.5, no_jev=True)

    ids_a = [m["motif_id"] for m in res_a["admitted"]]
    ids_b = [m["motif_id"] for m in res_b["admitted"]]
    assert ids_a
    assert ids_a == ids_b


def test_compile_motif_to_store_rejects_malformed_steps(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    (store / MOTIFS_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "motifs": {
                    "motif-bad": {
                        "motif_id": "motif-bad",
                        "label": "bad",
                        "steps": ["not-a-dict", "also-not-a-dict"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="malformed steps"):
        compile_motif_to_store("motif-bad", store_dir=store)


@pytest.mark.parametrize("metric", ["behavior_freedom", "success_rate"])
def test_compile_motif_to_store_rejects_non_finite_metrics(tmp_path: Path, metric: str) -> None:
    store = tmp_path / "store"
    store.mkdir()
    motif = {
        "motif_id": "motif-nan",
        "label": "nan-metric",
        "steps": [
            {"tool_name": "read_file", "signature": "read_file"},
            {"tool_name": "grep_search", "signature": "grep_search"},
        ],
        "behavior_freedom": 0.0,
        "support": 3,
        "success_rate": 1.0,
    }
    motif[metric] = float("nan")
    (store / MOTIFS_FILENAME).write_text(
        json.dumps({"schema_version": "1.0", "motifs": {"motif-nan": motif}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=metric):
        compile_motif_to_store("motif-nan", store_dir=store)
