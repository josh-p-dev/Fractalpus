"""Behavioral tests for the Hybrid Workflow-to-SmartScript Compiler and CLI."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.commands import get_command_spec
from fractalpus.smartscripts.dag import DagPlan
from fractalpus.smartscripts.hybrid_workflow_compiler import (
    DEFAULT_EMBEDDED_S2_MODEL,
    DEFAULT_JEV_MODEL,
    GEAR_AGENTIC_ESCALATE,
    GEAR_BLOOD_S0,
    GEAR_EMBEDDED_S2,
    GEAR_JEV_S1,
    SCHEMA_VERSION,
    classify_step_gear,
    compile_workflow,
    detect_cycles,
    generalize_multi_trace,
    scan_bucket_a_violations,
    validate_hybrid_dag,
)


def _read_ledger_entries(ops_dir: Path) -> list[dict[str, Any]]:
    ledger_path = ops_dir / "capability_ledger.jsonl"
    assert ledger_path.is_file(), f"expected ledger file at {ledger_path}"
    rows: list[dict[str, Any]] = []
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def _make_four_gear_workflow() -> dict[str, Any]:
    return {
        "workflow_id": "wf-four-gear-demo",
        "steps": [
            {
                "id": "gather_status",
                "label": "Collect git status",
                "command": "git status --short",
                "output_schema": {"stdout": "str", "changed_count": "int"},
            },
            {
                "id": "gate_changes",
                "label": "Decide if changes look risky",
                "kind": "jev_s1",
                "wire_type": "noul",
                "question": "Are there risky changes requiring summary?",
                "depends_on": ["gather_status"],
                "input_schema": {"stdout": "str"},
                "output_schema": {"verdict": "str", "score": "float"},
            },
            {
                "id": "summarize_diff",
                "label": "Summarize findings in prose",
                "prompt_template": "Summarize the repository status findings.",
                "depends_on": ["gate_changes"],
                "input_schema": {"verdict": "str", "score": "float"},
                "output_schema": {"summary": "str"},
            },
            {
                "id": "escalate_novel",
                "label": "Handle novel ambiguous failure",
                "novel": True,
                "ambiguous": True,
                "depends_on": ["summarize_diff"],
                "input_schema": {"summary": "str"},
                "output_schema": {"resolution": "str"},
            },
        ],
        "edges": [
            {
                "source": "gather_status",
                "target": "gate_changes",
                "condition_type": "on_success",
                "output_binding": "stdout",
                "input_binding": "stdout",
                "value_type": "str",
            },
            {
                "source": "gate_changes",
                "target": "summarize_diff",
                "condition_type": "noul",
                "output_binding": "score",
                "input_binding": "score",
                "value_type": "float",
            },
            {
                "source": "summarize_diff",
                "target": "escalate_novel",
                "condition_type": "escalate",
                "output_binding": "summary",
                "input_binding": "summary",
                "value_type": "str",
            },
        ],
    }


def _invoke_cli(
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    stdin_text: str | None = None,
) -> tuple[int, str, str]:
    if stdin_text is not None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_text))
    code = cli_main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


# ---------------------------------------------------------------------------
# 1. 4-Gear Classification
# ---------------------------------------------------------------------------


def test_classifies_blood_s0_shell_and_git_read_steps() -> None:
    shell_res = classify_step_gear({"id": "s1", "command": "git status --short"})
    pytest_res = classify_step_gear({"id": "s2", "command": "pytest tests/unit"})
    read_res = classify_step_gear({"id": "s3", "tool": "read_file", "path": "README.md"})

    for res in (shell_res, pytest_res, read_res):
        assert res["gear"] == GEAR_BLOOD_S0
        assert res["dag_kind"] == "det"
        assert res["model"] is None
        assert res["wire_type"] is None
        assert isinstance(res["reason"], str) and res["reason"]


def test_classifies_jev_s1_calibrated_wire_types_and_model() -> None:
    noul_res = classify_step_gear(
        {"id": "j1", "action": "gate", "wire_type": "noul", "question": "Is PR safe?"}
    )
    choice_res = classify_step_gear(
        {"id": "j2", "action": "classify", "wire_type": "choice", "options": ["a", "b"]}
    )
    score_res = classify_step_gear(
        {"id": "j3", "action": "triage", "wire_type": "score"}
    )
    box_res = classify_step_gear(
        {"id": "j4", "action": "decision", "wire_type": "box"}
    )

    for res, expected_wire in (
        (noul_res, "noul"),
        (choice_res, "choice"),
        (score_res, "score"),
        (box_res, "box"),
    ):
        assert res["gear"] == GEAR_JEV_S1
        assert res["dag_kind"] == "jev_s1"
        assert res["model"] == DEFAULT_JEV_MODEL
        assert res["model"] == "jev-1.16.0"
        assert res["wire_type"] == expected_wire


def test_classifies_embedded_s2_synthesis_and_prose_steps() -> None:
    summary_res = classify_step_gear(
        {"id": "e1", "action": "summarize", "prompt": "Summarize the diff."}
    )
    draft_res = classify_step_gear(
        {"id": "e2", "label": "Draft release notes prose", "task": "draft changelog"}
    )

    for res in (summary_res, draft_res):
        assert res["gear"] == GEAR_EMBEDDED_S2
        assert res["dag_kind"] == "embedded_s2"
        assert res["model"] == DEFAULT_EMBEDDED_S2_MODEL
        assert res["model"] == "deepseek/deepseek-v4.1-flash-1214"


def test_classifies_agentic_escalate_on_novel_ambiguous_and_low_confidence() -> None:
    novel_res = classify_step_gear({"id": "a1", "novel": True, "label": "Unknown error"})
    ambig_res = classify_step_gear(
        {"id": "a2", "ambiguous": True, "label": "Unclear ownership"}
    )
    low_conf_res = classify_step_gear(
        {"id": "a3", "command": "git status", "confidence": 0.42}
    )

    for res in (novel_res, ambig_res, low_conf_res):
        assert res["gear"] == GEAR_AGENTIC_ESCALATE
        assert res["dag_kind"] == "escalate_s2"


def test_honors_explicit_gear_override_and_aliases() -> None:
    det_alias = classify_step_gear(
        {"id": "o1", "gear": "det", "prompt": "Summarize something"}
    )
    llm_alias = classify_step_gear(
        {"id": "o2", "gear": "llm_s2", "command": "git status"}
    )
    esc_alias = classify_step_gear(
        {"id": "o3", "gear": "escalate_s2", "command": "pytest"}
    )
    jev_explicit = classify_step_gear(
        {"id": "o4", "gear": GEAR_JEV_S1, "wire_type": "choice", "command": "echo ok"}
    )

    assert det_alias["gear"] == GEAR_BLOOD_S0
    assert llm_alias["gear"] == GEAR_EMBEDDED_S2
    assert esc_alias["gear"] == GEAR_AGENTIC_ESCALATE
    assert jev_explicit["gear"] == GEAR_JEV_S1
    assert jev_explicit["wire_type"] == "choice"


# ---------------------------------------------------------------------------
# 2. Valid 4-Gear Hybrid smartscript.v2 DAG Compilation
# ---------------------------------------------------------------------------


def test_compiles_four_gear_hybrid_dag_and_roundtrips_dag_plan(tmp_path: Path) -> None:
    payload = _make_four_gear_workflow()
    res = compile_workflow(payload, ops_dir=tmp_path, emit_telemetry=True)

    assert res.ok is True
    assert res.schema_version == SCHEMA_VERSION == "smartscript.v2"
    assert res.bucket_a_violations == ()
    assert res.canonical_hash and len(res.canonical_hash) == 64

    for gear in (GEAR_BLOOD_S0, GEAR_JEV_S1, GEAR_EMBEDDED_S2, GEAR_AGENTIC_ESCALATE):
        assert res.gear_summary.get(gear, 0) >= 1

    plan = DagPlan.from_dict(res.dag)
    assert plan.schema_version == "smartscript.v2"
    assert plan.to_dict() == DagPlan.from_dict(plan.to_dict()).to_dict()
    assert len(res.edges) == 3
    assert [
        (
            e["source"],
            e["target"],
            e["condition_type"],
            e["output_binding"],
            e["input_binding"],
            e["value_type"],
        )
        for e in res.edges
    ] == [
        ("gather_status", "gate_changes", "on_success", "stdout", "stdout", "str"),
        ("gate_changes", "summarize_diff", "noul", "score", "score", "float"),
        ("summarize_diff", "escalate_novel", "escalate", "summary", "summary", "str"),
    ]
    assert res.telemetry.get("ledger_emitted") is True

    # Modifying an explicit edge changes the canonical hash.
    modified = _make_four_gear_workflow()
    modified["edges"][0]["condition_type"] = "always"
    res_mod = compile_workflow(modified, emit_telemetry=False)
    assert res_mod.ok is True
    assert res_mod.canonical_hash != res.canonical_hash

    # Adding a cycle edge to the 4-gear trace payload fails closed.
    cyclic = _make_four_gear_workflow()
    cyclic["edges"].append(
        {"source": "escalate_novel", "target": "gather_status", "condition_type": "always"}
    )
    res_cyc = compile_workflow(cyclic, emit_telemetry=False)
    assert res_cyc.ok is False
    assert res_cyc.validation["cycle_paths"]


def test_compiled_canonical_hash_is_deterministic_across_key_orders() -> None:
    wf_a = _make_four_gear_workflow()
    wf_b = {
        "edges": [dict(reversed(list(e.items()))) for e in wf_a["edges"]],
        "steps": [dict(reversed(list(s.items()))) for s in wf_a["steps"]],
        "workflow_id": wf_a["workflow_id"],
    }

    res_a = compile_workflow(wf_a, emit_telemetry=False)
    res_b = compile_workflow(wf_b, emit_telemetry=False)

    assert res_a.ok is True and res_b.ok is True
    assert res_a.canonical_hash == res_b.canonical_hash
    assert res_a.dag == res_b.dag


# ---------------------------------------------------------------------------
# 3. G9 Static Ban
# ---------------------------------------------------------------------------


def test_rejects_jev_s1_node_with_cron_trigger_under_g9() -> None:
    dag_payload = {
        "schema_version": "smartscript.v2",
        "dag_id": "g9-bad-cron",
        "nodes": [
            {
                "id": "cron_jev",
                "kind": "jev_s1",
                "gear": "jev_s1",
                "spec": {
                    "wire_type": "noul",
                    "question": "Check status?",
                    "trigger": "cron",
                },
            }
        ],
        "edges": [],
    }

    validation = validate_hybrid_dag(dag_payload)
    assert validation.valid is False
    error_text = " ".join(str(err) for err in validation.errors).lower()
    assert "g9" in error_text or "cron" in error_text or "timer" in error_text


# ---------------------------------------------------------------------------
# 4. Cycle Detection (Fail-Closed)
# ---------------------------------------------------------------------------


def test_detects_self_loop_cycle_and_fails_closed() -> None:
    cycles = detect_cycles(["a"], [{"source": "a", "target": "a"}])
    assert ("a", "a") in cycles

    res = compile_workflow(
        {
            "workflow_id": "wf-self-loop",
            "nodes": [
                {
                    "id": "a",
                    "kind": "det",
                    "gear": "blood_s0",
                    "spec": {"command": "echo hi"},
                    "depends_on": ["a"],
                }
            ],
            "edges": [{"source": "a", "target": "a", "condition_type": "always"}],
        },
        emit_telemetry=False,
    )
    assert res.ok is False
    assert ("a", "a") in res.validation["cycle_paths"] or ["a", "a"] in res.validation[
        "cycle_paths"
    ]


def test_detects_two_node_cycle_and_fails_closed() -> None:
    cycles = detect_cycles(
        ["a", "b"],
        [{"source": "a", "target": "b"}, {"source": "b", "target": "a"}],
    )
    assert ("a", "b", "a") in cycles

    validation = validate_hybrid_dag(
        {
            "schema_version": "smartscript.v2",
            "dag_id": "wf-two-cycle",
            "nodes": [
                {"id": "a", "kind": "det", "gear": "blood_s0", "spec": {"command": "echo a"}},
                {"id": "b", "kind": "det", "gear": "blood_s0", "spec": {"command": "echo b"}},
            ],
            "edges": [
                {"source": "a", "target": "b", "condition_type": "always"},
                {"source": "b", "target": "a", "condition_type": "always"},
            ],
        }
    )
    assert validation.valid is False
    assert ("a", "b", "a") in validation.cycle_paths


def test_detects_three_node_cycle_and_fails_closed() -> None:
    cycles = detect_cycles(
        ["a", "b", "c"],
        [
            {"source": "a", "target": "b"},
            {"source": "b", "target": "c"},
            {"source": "c", "target": "a"},
        ],
    )
    assert ("a", "b", "c", "a") in cycles

    validation = validate_hybrid_dag(
        {
            "schema_version": "smartscript.v2",
            "dag_id": "wf-three-cycle",
            "nodes": [
                {"id": "a", "kind": "det", "gear": "blood_s0", "spec": {"command": "echo a"}},
                {"id": "b", "kind": "det", "gear": "blood_s0", "spec": {"command": "echo b"}},
                {"id": "c", "kind": "det", "gear": "blood_s0", "spec": {"command": "echo c"}},
            ],
            "edges": [
                {"source": "a", "target": "b", "condition_type": "always"},
                {"source": "b", "target": "c", "condition_type": "always"},
                {"source": "c", "target": "a", "condition_type": "always"},
            ],
        }
    )
    assert validation.valid is False
    assert ("a", "b", "c", "a") in validation.cycle_paths


# ---------------------------------------------------------------------------
# 5. Typed Edge Schema Validation
# ---------------------------------------------------------------------------


def test_accepts_valid_typed_edges_and_int_to_float_widening() -> None:
    dag_payload = {
        "schema_version": "smartscript.v2",
        "dag_id": "wf-widening",
        "nodes": [
            {
                "id": "count_files",
                "kind": "det",
                "gear": "blood_s0",
                "spec": {"command": "echo 5"},
                "output_schema": {"file_count": "int"},
            },
            {
                "id": "score_risk",
                "kind": "embedded_s2",
                "gear": "embedded_s2",
                "depends_on": ["count_files"],
                "spec": {"prompt_template": "Analyze count"},
                "input_schema": {"ratio": "float"},
                "output_schema": {"summary": "str"},
            },
        ],
        "edges": [
            {
                "source": "count_files",
                "target": "score_risk",
                "condition_type": "on_success",
                "output_binding": "file_count",
                "input_binding": "ratio",
                "value_type": "float",
            }
        ],
    }

    validation = validate_hybrid_dag(dag_payload)
    assert validation.valid is True
    assert validation.errors == ()


def test_rejects_edge_with_unknown_source_or_target() -> None:
    validation = validate_hybrid_dag(
        {
            "schema_version": "smartscript.v2",
            "dag_id": "wf-unknown-edge",
            "nodes": [
                {"id": "only_node", "kind": "det", "gear": "blood_s0", "spec": {"command": "echo ok"}}
            ],
            "edges": [
                {"source": "ghost_src", "target": "only_node", "condition_type": "always"},
                {"source": "only_node", "target": "ghost_dst", "condition_type": "always"},
            ],
        }
    )
    assert validation.valid is False
    assert len(validation.errors) >= 2


def test_rejects_edge_with_invalid_condition_type() -> None:
    validation = validate_hybrid_dag(
        {
            "schema_version": "smartscript.v2",
            "dag_id": "wf-bad-cond",
            "nodes": [
                {"id": "n1", "kind": "det", "gear": "blood_s0", "spec": {"command": "echo 1"}},
                {"id": "n2", "kind": "det", "gear": "blood_s0", "spec": {"command": "echo 2"}},
            ],
            "edges": [
                {"source": "n1", "target": "n2", "condition_type": "maybe_later"}
            ],
        }
    )
    assert validation.valid is False
    error_text = " ".join(str(err) for err in validation.errors).lower()
    assert "condition_type" in error_text or "maybe_later" in error_text


def test_rejects_blood_s0_emitting_calibrated_decision_edge() -> None:
    for cond in ("noul", "choice"):
        validation = validate_hybrid_dag(
            {
                "schema_version": "smartscript.v2",
                "dag_id": f"wf-blood-{cond}",
                "nodes": [
                    {"id": "det_a", "kind": "det", "gear": "blood_s0", "spec": {"command": "echo a"}},
                    {"id": "det_b", "kind": "det", "gear": "blood_s0", "spec": {"command": "echo b"}},
                ],
                "edges": [
                    {"source": "det_a", "target": "det_b", "condition_type": cond}
                ],
            }
        )
        assert validation.valid is False


def test_rejects_mismatched_binding_keys_and_incompatible_types() -> None:
    bad_key_validation = validate_hybrid_dag(
        {
            "schema_version": "smartscript.v2",
            "dag_id": "wf-bad-binding-key",
            "nodes": [
                {
                    "id": "src",
                    "kind": "det",
                    "gear": "blood_s0",
                    "spec": {"command": "echo ok"},
                    "output_schema": {"stdout": "str"},
                },
                {
                    "id": "dst",
                    "kind": "det",
                    "gear": "blood_s0",
                    "spec": {"command": "echo next"},
                    "input_schema": {"expected_input": "str"},
                },
            ],
            "edges": [
                {
                    "source": "src",
                    "target": "dst",
                    "condition_type": "on_success",
                    "output_binding": "missing_out",
                    "input_binding": "missing_in",
                }
            ],
        }
    )
    assert bad_key_validation.valid is False

    bad_type_validation = validate_hybrid_dag(
        {
            "schema_version": "smartscript.v2",
            "dag_id": "wf-bad-binding-type",
            "nodes": [
                {
                    "id": "src",
                    "kind": "det",
                    "gear": "blood_s0",
                    "spec": {"command": "echo text"},
                    "output_schema": {"label": "str"},
                },
                {
                    "id": "dst",
                    "kind": "det",
                    "gear": "blood_s0",
                    "spec": {"command": "echo num"},
                    "input_schema": {"count": "int"},
                },
            ],
            "edges": [
                {
                    "source": "src",
                    "target": "dst",
                    "condition_type": "on_success",
                    "output_binding": "label",
                    "input_binding": "count",
                }
            ],
        }
    )
    assert bad_type_validation.valid is False


# ---------------------------------------------------------------------------
# 6. Bucket-A Safety Rails (Fail-Closed)
# ---------------------------------------------------------------------------


def test_blocks_sensitive_secret_file_reads_env_pem_and_ssh_key() -> None:
    for cmd in ("cat .env", "type server.pem", "cat ~/.ssh/id_rsa"):
        violations = scan_bucket_a_violations({"steps": [{"id": "s1", "command": cmd}]})
        assert violations, f"expected Bucket-A violation for: {cmd}"


def test_blocks_secret_literals_and_redacts_evidence() -> None:
    fake_ghp = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"
    fake_akia = "AKIA" + "0123456789ABCDEF"

    for secret in (fake_ghp, fake_akia):
        violations = scan_bucket_a_violations(
            {"steps": [{"id": "s1", "command": f"echo {secret}"}]}
        )
        assert violations, "expected secret_literal violation"
        for violation in violations:
            assert secret not in str(violation.get("evidence", ""))
            assert secret not in str(violation.get("message", ""))


def test_blocks_destructive_delete_and_git_history_rewrites() -> None:
    dangerous_cmds = (
        "rm -rf /tmp/build",
        "Remove-Item -Recurse -Force ./dist",
        "git push --force origin main",
        "git commit --no-verify -m oops",
        "git reset --hard HEAD~1",
    )
    for cmd in dangerous_cmds:
        violations = scan_bucket_a_violations({"steps": [{"id": "s1", "command": cmd}]})
        assert violations, f"expected Bucket-A violation for: {cmd}"


def test_allows_safe_read_and_test_commands_without_violations() -> None:
    safe_payload = {
        "steps": [
            {"id": "s1", "command": "git status"},
            {"id": "s2", "command": "pytest tests/"},
        ]
    }
    assert scan_bucket_a_violations(safe_payload) == []


# ---------------------------------------------------------------------------
# 7. Multi-Trace Parameter Generalization
# ---------------------------------------------------------------------------


def test_generalizes_two_traces_into_parameterized_template() -> None:
    traces = [
        {
            "trace_id": "t1",
            "steps": [
                {
                    "id": "checkout",
                    "tool": "git",
                    "command": "git checkout feat/alpha",
                    "args": {"branch": "feat/alpha", "retries": 2},
                },
                {
                    "id": "test_path",
                    "tool": "pytest",
                    "command": "pytest tests/test_alpha.py --maxfail=1",
                    "args": {"path": "tests/test_alpha.py", "issue": "ISS-101", "maxfail": 1},
                },
            ],
        },
        {
            "trace_id": "t2",
            "steps": [
                {
                    "id": "checkout",
                    "tool": "git",
                    "command": "git checkout feat/beta",
                    "args": {"branch": "feat/beta", "retries": 4},
                },
                {
                    "id": "test_path",
                    "tool": "pytest",
                    "command": "pytest tests/test_beta.py --maxfail=3",
                    "args": {"path": "tests/test_beta.py", "issue": "ISS-202", "maxfail": 3},
                },
            ],
        },
    ]

    generalized = generalize_multi_trace(traces, workflow_id="wf-generalized")
    assert generalized["template_generalized"] is True
    assert generalized["trace_count"] == 2
    assert len(generalized["parameters"]) >= 2

    compiled = compile_workflow({"traces": traces}, workflow_id="wf-generalized", emit_telemetry=False)
    assert compiled.ok is True
    assert compiled.template_generalized is True
    assert compiled.source_trace_count == 2
    assert compiled.parameters

    compiled_json = json.dumps(compiled.dag)
    assert "{{" in compiled_json and "}}" in compiled_json


def test_aligns_three_trace_spine_and_drops_unaligned_extra_step() -> None:
    traces = [
        {
            "steps": [
                {"id": "s1", "tool": "git", "command": "git status"},
                {"id": "s2", "tool": "pytest", "command": "pytest tests/a.py"},
            ]
        },
        {
            "steps": [
                {"id": "s1", "tool": "git", "command": "git status"},
                {"id": "extra_one_off", "tool": "ruff", "command": "ruff check src/"},
                {"id": "s2", "tool": "pytest", "command": "pytest tests/b.py"},
            ]
        },
        {
            "steps": [
                {"id": "s1", "tool": "git", "command": "git status"},
                {"id": "s2", "tool": "pytest", "command": "pytest tests/c.py"},
            ]
        },
    ]

    generalized = generalize_multi_trace(traces, workflow_id="wf-spine")
    assert generalized["trace_count"] == 3
    assert generalized["template_generalized"] is True
    assert len(generalized["aligned_steps"]) == 2
    assert len(generalized["dropped_unaligned_steps"]) >= 1


# ---------------------------------------------------------------------------
# 8. Real CLI Execution
# ---------------------------------------------------------------------------


def test_cli_autodiscovers_smartscript_compile_command_spec() -> None:
    spec = get_command_spec("smartscript-compile")
    assert spec is not None
    assert spec.name == "smartscript-compile"
    assert spec.group == "smartscripts"


def test_cli_compile_from_file_writes_output_and_emits_ledger_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    in_file = tmp_path / "workflow.json"
    out_file = tmp_path / "compiled.json"
    ops_dir = tmp_path / "ops"
    in_file.write_text(json.dumps(_make_four_gear_workflow()), encoding="utf-8")

    code, out, _err = _invoke_cli(
        [
            "smartscript-compile",
            "compile",
            str(in_file),
            "--out",
            str(out_file),
            "--ops-dir",
            str(ops_dir),
            "--json",
        ],
        monkeypatch,
        capsys,
    )

    assert code == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["schema_version"] == "smartscript.v2"
    assert out_file.is_file()
    written = json.loads(out_file.read_text(encoding="utf-8"))
    assert written["schema_version"] == "smartscript.v2"

    entries = _read_ledger_entries(ops_dir)
    assert entries
    blob = json.dumps(entries)
    assert "DecisionContractV1" in blob
    assert "DecisionEffectV1" in blob


def test_cli_compile_from_stdin_emits_valid_json_dag(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    raw = json.dumps(_make_four_gear_workflow())
    code, out, _err = _invoke_cli(
        ["smartscript-compile", "compile", "-", "--json"],
        monkeypatch,
        capsys,
        stdin_text=raw,
    )

    assert code == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["dag"]["schema_version"] == "smartscript.v2"


def test_cli_validate_passes_valid_and_rejects_cyclic_and_bucket_a_without_writing_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    valid_file = tmp_path / "valid.json"
    cyclic_file = tmp_path / "cyclic.json"
    unsafe_file = tmp_path / "unsafe.json"
    broken_out = tmp_path / "should_not_exist.json"

    valid_file.write_text(json.dumps(_make_four_gear_workflow()), encoding="utf-8")
    cyclic_file.write_text(
        json.dumps(
            {
                "schema_version": "smartscript.v2",
                "dag_id": "cli-cycle",
                "nodes": [
                    {"id": "a", "kind": "det", "gear": "blood_s0", "spec": {"command": "echo a"}},
                    {"id": "b", "kind": "det", "gear": "blood_s0", "spec": {"command": "echo b"}},
                ],
                "edges": [
                    {"source": "a", "target": "b", "condition_type": "always"},
                    {"source": "b", "target": "a", "condition_type": "always"},
                ],
            }
        ),
        encoding="utf-8",
    )
    unsafe_file.write_text(
        json.dumps({"steps": [{"id": "bad", "command": "rm -rf /tmp/oops"}]}),
        encoding="utf-8",
    )

    code_ok, out_ok, _ = _invoke_cli(
        ["smartscript-compile", "validate", str(valid_file), "--json"],
        monkeypatch,
        capsys,
    )
    assert code_ok == 0
    assert json.loads(out_ok)["valid"] is True

    code_cycle, out_cycle, _ = _invoke_cli(
        ["smartscript-compile", "validate", str(cyclic_file), "--json"],
        monkeypatch,
        capsys,
    )
    assert code_cycle == 2
    cycle_data = json.loads(out_cycle)
    assert cycle_data["valid"] is False
    assert cycle_data["cycle_paths"]

    code_unsafe, out_unsafe, _ = _invoke_cli(
        [
            "smartscript-compile",
            "compile",
            str(unsafe_file),
            "--out",
            str(broken_out),
            "--json",
        ],
        monkeypatch,
        capsys,
    )
    assert code_unsafe == 2
    unsafe_data = json.loads(out_unsafe)
    assert unsafe_data["bucket_a_violations"]
    assert not broken_out.exists()


def test_cli_explain_on_compiled_dag_and_raw_trace_reports_savings_and_telemetry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    raw_trace = _make_four_gear_workflow()
    compiled = compile_workflow(raw_trace, emit_telemetry=False)
    assert compiled.ok is True

    raw_file = tmp_path / "raw_trace.json"
    dag_file = tmp_path / "compiled_dag.json"
    ops_dir = tmp_path / "ops"
    raw_file.write_text(json.dumps(raw_trace), encoding="utf-8")
    dag_file.write_text(json.dumps(compiled.dag), encoding="utf-8")

    for target in (raw_file, dag_file):
        code, out, _ = _invoke_cli(
            [
                "smartscript-compile",
                "explain",
                str(target),
                "--ops-dir",
                str(ops_dir),
                "--json",
            ],
            monkeypatch,
            capsys,
        )
        assert code == 0
        data = json.loads(out)
        for key in ("gear_summary", "gear_routing", "estimated_savings", "summary"):
            assert key in data

    entries = _read_ledger_entries(ops_dir)
    assert entries


def test_cli_handles_missing_file_and_invalid_json_with_exit_code_two(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "does_not_exist.json"
    bad_json = tmp_path / "broken.json"
    bad_json.write_text("{not valid json", encoding="utf-8")

    code_missing, out_missing, _ = _invoke_cli(
        ["smartscript-compile", "validate", str(missing), "--json"],
        monkeypatch,
        capsys,
    )
    assert code_missing == 2
    assert json.loads(out_missing)["ok"] is False

    code_bad, out_bad, _ = _invoke_cli(
        ["smartscript-compile", "compile", str(bad_json), "--json"],
        monkeypatch,
        capsys,
    )
    assert code_bad == 2
    assert json.loads(out_bad)["ok"] is False


def test_cli_subprocess_smoke_compile_and_validate(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    in_file = tmp_path / "wf.json"
    out_file = tmp_path / "wf_compiled.json"
    in_file.write_text(json.dumps(_make_four_gear_workflow()), encoding="utf-8")

    compile_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.cli",
            "smartscript-compile",
            "compile",
            str(in_file),
            "--out",
            str(out_file),
            "--json",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert compile_proc.returncode == 0, compile_proc.stderr
    assert json.loads(compile_proc.stdout)["ok"] is True
    assert out_file.is_file()

    validate_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.cli",
            "smartscript-compile",
            "validate",
            str(out_file),
            "--json",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert validate_proc.returncode == 0, validate_proc.stderr
    assert json.loads(validate_proc.stdout)["valid"] is True


# ---------------------------------------------------------------------------
# 9. Audit Regression Tests
# ---------------------------------------------------------------------------


def test_raw_nodes_topo_order_respects_explicit_edges() -> None:
    payload = {
        "schema_version": "smartscript.v2",
        "dag_id": "wf-topo-explicit-edge",
        "nodes": [
            {"id": "b", "kind": "det", "gear": "blood_s0", "spec": {"command": "echo b"}},
            {"id": "a", "kind": "det", "gear": "blood_s0", "spec": {"command": "echo a"}},
        ],
        "edges": [{"source": "a", "target": "b", "condition_type": "on_success"}],
    }
    validation = validate_hybrid_dag(payload)
    assert validation.valid is True
    assert list(validation.topo_order) == ["a", "b"]

    compiled = compile_workflow(payload, emit_telemetry=False)
    assert compiled.ok is True
    assert list(compiled.validation["topo_order"]) == ["a", "b"]


def test_raw_jev_s1_trace_step_with_cron_trigger_fails_g9() -> None:
    res = compile_workflow(
        {
            "workflow_id": "wf-raw-g9-cron",
            "steps": [
                {
                    "id": "scheduled_gate",
                    "kind": "jev_s1",
                    "wire_type": "noul",
                    "question": "Should we deploy?",
                    "trigger": "cron",
                }
            ],
        },
        emit_telemetry=False,
    )
    assert res.ok is False
    error_text = json.dumps(res.validation.get("errors", [])).lower()
    assert "g9" in error_text or "cron" in error_text or "timer" in error_text


def test_disjoint_multi_trace_fails_closed_without_zero_node_success() -> None:
    disjoint_traces = [
        {"steps": [{"id": "s1", "tool": "git", "command": "git status"}]},
        {"steps": [{"id": "s2", "tool": "pytest", "command": "pytest tests/"}]},
    ]
    with pytest.raises(ValueError):
        generalize_multi_trace(disjoint_traces, workflow_id="wf-disjoint")

    compiled = compile_workflow(
        {"traces": disjoint_traces}, workflow_id="wf-disjoint", emit_telemetry=False
    )
    assert compiled.ok is False


def test_unequal_command_arity_does_not_truncate_trailing_arguments() -> None:
    traces = [
        {
            "steps": [
                {"id": "run_tests", "tool": "pytest", "command": "pytest tests/a.py"},
            ]
        },
        {
            "steps": [
                {
                    "id": "run_tests",
                    "tool": "pytest",
                    "command": "pytest tests/a.py -k smoke",
                },
            ]
        },
    ]
    generalized = generalize_multi_trace(traces, workflow_id="wf-arity")
    assert generalized["template_generalized"] is True
    assert generalized["aligned_steps"]
    step_cmd = str(generalized["aligned_steps"][0].get("command", ""))
    # Must not silently drop "-k" / "smoke" by truncating to the shorter command.
    assert "-k" in step_cmd or "{{" in step_cmd or step_cmd != "pytest tests/a.py"


def test_cli_rejects_out_aliasing_input_and_preserves_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    in_file = tmp_path / "workflow.json"
    original_text = json.dumps(_make_four_gear_workflow())
    in_file.write_text(original_text, encoding="utf-8")

    code, out, _ = _invoke_cli(
        [
            "smartscript-compile",
            "compile",
            str(in_file),
            "--out",
            str(in_file),
            "--json",
        ],
        monkeypatch,
        capsys,
    )
    assert code == 2
    assert json.loads(out)["ok"] is False
    assert in_file.read_text(encoding="utf-8") == original_text


def test_harmless_git_status_labeled_with_dot_key_passes_bucket_a() -> None:
    payload = {
        "steps": [
            {
                "id": "s1",
                "label": "Report order.key",
                "command": "git status --short",
            }
        ]
    }
    assert scan_bucket_a_violations(payload) == []


def test_edge_value_type_mismatch_between_int_schemas_fails_validation() -> None:
    validation = validate_hybrid_dag(
        {
            "schema_version": "smartscript.v2",
            "dag_id": "wf-edge-value-type-mismatch",
            "nodes": [
                {
                    "id": "src",
                    "kind": "det",
                    "gear": "blood_s0",
                    "spec": {"command": "echo 1"},
                    "output_schema": {"count": "int"},
                },
                {
                    "id": "dst",
                    "kind": "det",
                    "gear": "blood_s0",
                    "spec": {"command": "echo 2"},
                    "input_schema": {"total": "int"},
                },
            ],
            "edges": [
                {
                    "source": "src",
                    "target": "dst",
                    "condition_type": "on_success",
                    "output_binding": "count",
                    "input_binding": "total",
                    "value_type": "str",
                }
            ],
        }
    )
    assert validation.valid is False


def test_conflicting_kind_declarations_and_forbidden_jev_wire_type_fail() -> None:
    conflict = validate_hybrid_dag(
        {
            "schema_version": "smartscript.v2",
            "dag_id": "wf-conflict-kind",
            "nodes": [
                {
                    "id": "n1",
                    "kind": "det",
                    "dag_kind": "jev_s1",
                    "spec": {"command": "echo 1"},
                }
            ],
            "edges": [],
        }
    )
    assert conflict.valid is False

    bad_wire = validate_hybrid_dag(
        {
            "schema_version": "smartscript.v2",
            "dag_id": "wf-jev-json-wire",
            "nodes": [
                {
                    "id": "j1",
                    "kind": "jev_s1",
                    "gear": "jev_s1",
                    "spec": {"wire_type": "json", "question": "Valid?"},
                }
            ],
            "edges": [],
        }
    )
    assert bad_wire.valid is False


def test_embedded_s2_json_object_output_schema_preserved_in_compiled_dag() -> None:
    compiled = compile_workflow(
        {
            "schema_version": "smartscript.v2",
            "dag_id": "wf-s2-json-object",
            "nodes": [
                {
                    "id": "s2",
                    "kind": "embedded_s2",
                    "gear": "embedded_s2",
                    "spec": {
                        "prompt_template": "Return JSON summary",
                        "output_schema": "json_object",
                    },
                }
            ],
            "edges": [],
        },
        emit_telemetry=False,
    )
    assert compiled.ok is True
    nodes = compiled.dag.get("nodes", [])
    assert len(nodes) == 1
    assert nodes[0]["spec"]["output_schema"] == "json_object"


def test_detect_cycles_handles_deep_linear_chain_without_recursion_error() -> None:
    count = 1500
    node_ids = [f"n{i}" for i in range(count)]
    edges = [{"source": f"n{i}", "target": f"n{i + 1}"} for i in range(count - 1)]
    assert detect_cycles(node_ids, edges) == []


def test_malformed_inputs_and_invalid_utf8_fail_cleanly_with_exit_code_two(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bad_edges = tmp_path / "bad_edges.json"
    bad_edges.write_text(
        json.dumps(
            {
                "schema_version": "smartscript.v2",
                "nodes": [{"id": "n1", "kind": "det", "spec": {"command": "echo 1"}}],
                "edges": 42,
            }
        ),
        encoding="utf-8",
    )
    null_trace = tmp_path / "null_trace.json"
    null_trace.write_text(json.dumps({"traces": [None]}), encoding="utf-8")
    bad_utf8 = tmp_path / "bad_utf8.json"
    bad_utf8.write_bytes(b"\xff\xfe\x80\x81")

    for target in (bad_edges, null_trace, bad_utf8):
        code, out, _ = _invoke_cli(
            ["smartscript-compile", "compile", str(target), "--json"],
            monkeypatch,
            capsys,
        )
        assert code == 2
        assert json.loads(out)["ok"] is False


def test_validate_telemetry_attributes_validate_and_failed_out_not_effective(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    valid_file = tmp_path / "valid.json"
    valid_file.write_text(json.dumps(_make_four_gear_workflow()), encoding="utf-8")
    ops_dir = tmp_path / "ops"

    code, _out, _ = _invoke_cli(
        [
            "smartscript-compile",
            "validate",
            str(valid_file),
            "--ops-dir",
            str(ops_dir),
            "--json",
        ],
        monkeypatch,
        capsys,
    )
    assert code == 0
    entries = _read_ledger_entries(ops_dir)
    blob = json.dumps(entries).lower()
    assert "validate" in blob
    assert "compile" not in json.dumps(
        [e.get("phase") or e.get("activation_mechanism") or "" for e in entries]
    ).lower()

    # Point --out at an existing directory so atomic write fails; must not record EFFECTIVE.
    ops_fail = tmp_path / "ops_fail"
    out_dir_target = tmp_path / "existing_dir"
    out_dir_target.mkdir()

    code_fail, out_fail, _ = _invoke_cli(
        [
            "smartscript-compile",
            "compile",
            str(valid_file),
            "--out",
            str(out_dir_target),
            "--ops-dir",
            str(ops_fail),
            "--json",
        ],
        monkeypatch,
        capsys,
    )
    assert code_fail == 2
    assert json.loads(out_fail)["ok"] is False
    ledger_fail = ops_fail / "capability_ledger.jsonl"
    if ledger_fail.is_file():
        text = ledger_fail.read_text(encoding="utf-8")
        assert '"outcome": "EFFECTIVE"' not in text
        assert '"outcome":"EFFECTIVE"' not in text
