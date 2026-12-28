"""Behavioral tests for standalone MicroMindBlueprintV1 compiler and CLI."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.commands import discover_commands
from fractalpus.commands.distill_mind_cmd import register_parser as register_distill_mind_parser
from fractalpus.pilots.distill_mind import (
    BLUEPRINT_SCHEMA_VERSION,
    DEFAULT_FLOOR_MODEL,
    DEFAULT_JEV_MODEL,
    JevVerificationGateV1,
    MicroMindBlueprintV1,
    compile_blueprint,
    execute_blueprint,
    list_blueprints,
    load_blueprint,
    save_blueprint,
    validate_blueprint,
)
from fractalpus.sovereign.ephemeral_mind import EphemeralMindSpec


def _pr_triage_fixture() -> dict[str, Any]:
    return {
        "title": "PR Forensic Triage",
        "description": "Recurring pull request diff summary and merge-readiness audit.",
        "rules": [
            "Cite concrete changed file paths and test exit codes.",
            "Flag missing negative tests before approving.",
        ],
        "turns": [
            {
                "role": "user",
                "content": (
                    "Review PR #421 with "
                    + "sk-or-"
                    + "v1-"
                    + "1234567890abcdef1234567890abcdef"
                    + " redacted check."
                ),
                "tool_calls": [{"function": {"name": "git_diff"}}],
            },
            {
                "role": "assistant",
                "content": "Inspected diff and checked CI.",
                "tool_calls": [{"function": {"name": "gh_pr_checks"}}],
            },
            {
                "role": "user",
                "content": "Summarize verdict, risks, and missing checks as JSON.",
            },
        ],
        "evolved_scars": ["Never claim live_verified from unit tests alone."],
    }


def test_compile_pr_forensic_fixture_emits_valid_zero_cap_floor_blueprint() -> None:
    receipt = compile_blueprint(_pr_triage_fixture())
    bp = receipt.blueprint

    assert receipt.validation.ok is True
    assert receipt.validation.errors == ()
    assert bp.schema_version == BLUEPRINT_SCHEMA_VERSION
    assert bp.task_kind == "pr_forensic_summary"
    assert 1 <= bp.max_turns <= 5
    assert bp.model == DEFAULT_FLOOR_MODEL
    assert bp.provider_sort == "price"
    assert bp.budget_cap_usd is None
    assert bp.max_tokens is None
    assert bp.standalone_outside_ide is True
    assert bp.zero_context_rot is True
    assert bp.auto_dissolve is True
    assert bp.compiled_from_turns == 3
    assert bp.allowed_tools == ("git_diff", "gh_pr_checks")
    assert bp.output_schema["type"] == "object"
    assert "verdict" in bp.output_schema["properties"]
    assert len(bp.jev_gates) == 1
    assert bp.jev_gates[0].model == DEFAULT_JEV_MODEL
    assert "sk-or-v1-" not in bp.system_prompt
    assert bp.source_trace_digest


@pytest.mark.parametrize(
    ("fixture", "expected_kind"),
    [
        ({"title": "Lockfile CVE Advisory Check", "description": "Audit dependency vulnerabilities."}, "dependency_cve_audit"),
        ({"title": "Crash Log Root Cause", "description": "Triage Python traceback and stack trace."}, "log_root_cause_triage"),
        ({"title": "README Audit", "description": "Check documentation for doc drift against CLI flags."}, "doc_drift_check"),
    ],
)
def test_compile_infers_canonical_task_presets(fixture: dict[str, Any], expected_kind: str) -> None:
    receipt = compile_blueprint(fixture)
    assert receipt.validation.ok is True
    assert receipt.blueprint.task_kind == expected_kind
    assert 1 <= receipt.blueprint.max_turns <= 5
    assert receipt.blueprint.model == DEFAULT_FLOOR_MODEL
    assert receipt.blueprint.jev_gates[0].model == DEFAULT_JEV_MODEL


def test_ephemeral_mind_spec_and_json_round_trip() -> None:
    compiled = compile_blueprint(_pr_triage_fixture(), blueprint_id="pr-forensic-rt", max_turns=2)
    bp = compiled.blueprint

    spec = bp.to_ephemeral_mind_spec(context_slice="diff-hash-abc")
    assert isinstance(spec, EphemeralMindSpec)
    assert spec.max_turns == 2
    assert spec.resolved_model() == DEFAULT_FLOOR_MODEL
    assert spec.max_tokens is None
    assert spec.cartridge.allowed_tools == ("git_diff", "gh_pr_checks")

    rebuilt = MicroMindBlueprintV1.from_ephemeral_mind_spec(
        spec,
        task_kind=bp.task_kind,
        jev_gates=bp.jev_gates,
        source_trace_digest=bp.source_trace_digest,
        compiled_from_turns=bp.compiled_from_turns,
    )
    assert rebuilt.blueprint_id == bp.blueprint_id
    assert rebuilt.max_turns == bp.max_turns
    assert rebuilt.model == bp.model
    assert rebuilt.output_schema == bp.output_schema

    json_round_trip = MicroMindBlueprintV1.from_json(bp.to_json())
    assert json_round_trip.to_dict() == bp.to_dict()


def test_validation_rejects_turn_cap_violations_and_bad_routing() -> None:
    with pytest.raises(ValueError, match="max_turns"):
        compile_blueprint(_pr_triage_fixture(), max_turns=6)

    with pytest.raises(ValueError, match="max_turns"):
        compile_blueprint(_pr_triage_fixture(), max_turns=0)

    valid_dict = compile_blueprint(_pr_triage_fixture()).blueprint.to_dict()

    bad_sort = dict(valid_dict)
    bad_sort["provider"] = {"sort": "latency", "allow_fallbacks": True}
    res_sort = validate_blueprint(bad_sort)
    assert res_sort.ok is False
    assert any("price" in err for err in res_sort.errors)

    bad_model = dict(valid_dict)
    bad_model["model"] = "deepseek/deepseek-v4.1-flash-1214"
    res_model = validate_blueprint(bad_model)
    assert res_model.ok is False
    assert any(":floor" in err for err in res_model.errors)

    banned_model = dict(valid_dict)
    banned_model["model"] = "anthropic/claude-sonnet:floor"
    res_banned = validate_blueprint(banned_model)
    assert res_banned.ok is False
    assert any("banned" in err for err in res_banned.errors)

    bad_schema = dict(valid_dict)
    bad_schema["output_schema"] = {"type": "array"}
    res_schema = validate_blueprint(bad_schema)
    assert res_schema.ok is False
    assert any("output_schema" in err for err in res_schema.errors)

    bad_jev = dict(valid_dict)
    bad_jev["jev_gates"] = [
        JevVerificationGateV1(
            gate_id="wrong_model",
            instructions="Check output.",
            model="legacy-jev-0.1",
        ).to_dict()
    ]
    res_jev = validate_blueprint(bad_jev)
    assert res_jev.ok is False
    assert any(DEFAULT_JEV_MODEL in err for err in res_jev.errors)


def test_execute_blueprint_emits_dissolved_receipt_and_floor_payload() -> None:
    bp = compile_blueprint(_pr_triage_fixture(), max_turns=3).blueprint
    seen_payloads: list[dict[str, Any]] = []

    def stub_transport(payload: dict[str, Any]) -> dict[str, Any]:
        seen_payloads.append(payload)
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "verdict": "ready",
                                "summary": "All checks green; diff is scoped.",
                                "changed_subsystems": ["pilots/distill_mind"],
                                "risk_findings": [],
                                "missing_checks": [],
                            }
                        )
                    }
                }
            ],
            "usage": {"prompt_tokens": 120, "completion_tokens": 45},
        }

    def stub_jev(gate: JevVerificationGateV1, output: Any) -> dict[str, Any]:
        assert gate.model == DEFAULT_JEV_MODEL
        assert output["verdict"] == "ready"
        return {"score": 0.91, "call_id": "jev-test-1"}

    exec_res = execute_blueprint(
        bp,
        {"pr": 421},
        client_fn=stub_transport,
        jev_evaluator=stub_jev,
    )

    assert exec_res["ok"] is True
    assert exec_res["dissolved"] is True
    assert exec_res["jev_gates_ok"] is True
    assert exec_res["receipt"]["output_schema_ok"] is True
    assert exec_res["receipt"]["dissolved"] is True
    assert len(seen_payloads) == 1
    sent = seen_payloads[0]
    assert sent["model"] == DEFAULT_FLOOR_MODEL
    assert sent["provider"]["sort"] == "price"
    assert "max_tokens" not in sent


def test_store_helpers_and_cli_self_registration(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry = discover_commands(reload=True)
    assert "distill-mind" in registry

    spec_path = tmp_path / "pr_spec.json"
    spec_path.write_text(json.dumps(_pr_triage_fixture()), encoding="utf-8")
    store_dir = tmp_path / "blueprints"

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="cmd")
    register_distill_mind_parser(subparsers)

    # compile
    args_compile = parser.parse_args(
        ["distill-mind", "compile", "--input", str(spec_path), "--store-dir", str(store_dir), "--json"]
    )
    assert args_compile.func(args_compile) == 0
    compile_out = json.loads(capsys.readouterr().out)
    assert compile_out["validation"]["ok"] is True
    saved_path = Path(compile_out["saved_path"])
    assert saved_path.exists()

    # round-trip load + validate
    loaded = load_blueprint(saved_path)
    assert loaded.blueprint_id == compile_out["blueprint"]["blueprint_id"]

    args_validate = parser.parse_args(["distill-mind", "validate", "--input", str(saved_path)])
    assert args_validate.func(args_validate) == 0
    val_out = json.loads(capsys.readouterr().out)
    assert val_out["ok"] is True

    # list
    args_list = parser.parse_args(["distill-mind", "list", "--store-dir", str(store_dir)])
    assert args_list.func(args_list) == 0
    list_out = json.loads(capsys.readouterr().out)
    assert list_out["count"] == 1
    assert list_out["blueprints"][0]["ok"] is True

    # direct helper check
    extra_path = save_blueprint(loaded, store_dir=store_dir, filename="copy.json")
    assert extra_path.exists()
    assert len(list_blueprints(store_dir)) == 2


def test_required_jev_gates_fail_closed_and_preserve_dissolution_receipt() -> None:
    bp = compile_blueprint(_pr_triage_fixture(), max_turns=3).blueprint

    def ok_transport(_payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "verdict": "ready",
                                "summary": "Scoped change.",
                                "changed_subsystems": ["pilots"],
                                "risk_findings": [],
                                "missing_checks": [],
                            }
                        )
                    }
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20},
        }

    # Missing evaluator must fail closed for required gate
    missing = execute_blueprint(bp, {"pr": 1}, client_fn=ok_transport, jev_evaluator=None)
    assert missing["ok"] is False
    assert missing["jev_gates_ok"] is False
    assert missing["dissolved"] is True
    assert missing["jev_gate_results"][0]["detail"]["error"] == "jev_evaluator_missing"

    # String "false" must never coerce to truthy True
    bad_str = execute_blueprint(
        bp,
        {"pr": 1},
        client_fn=ok_transport,
        jev_evaluator=lambda _g, _o: {"passed": "false", "score": 0},
    )
    assert bad_str["ok"] is False
    assert bad_str["jev_gates_ok"] is False
    assert bad_str["dissolved"] is True

    # Evaluator exception must be captured while preserving dissolution receipt
    def exploding_jev(_g: JevVerificationGateV1, _o: Any) -> dict[str, Any]:
        raise RuntimeError("jev_timeout")

    exploded = execute_blueprint(bp, {"pr": 1}, client_fn=ok_transport, jev_evaluator=exploding_jev)
    assert exploded["ok"] is False
    assert exploded["jev_gates_ok"] is False
    assert exploded["dissolved"] is True
    assert "jev_timeout" in exploded["jev_gate_results"][0]["detail"]["error"]


def test_explicit_allowed_tools_not_expanded_by_history() -> None:
    fixture = _pr_triage_fixture()
    fixture["allowed_tools"] = []
    bp = compile_blueprint(fixture).blueprint
    assert bp.allowed_tools == ()

    fixture_restricted = _pr_triage_fixture()
    fixture_restricted["allowed_tools"] = ["only_read_diff"]
    bp_restricted = compile_blueprint(fixture_restricted).blueprint
    assert bp_restricted.allowed_tools == ("only_read_diff",)


def test_routing_conflicts_and_unenforced_caps_rejected() -> None:
    base = compile_blueprint(_pr_triage_fixture()).blueprint.to_dict()

    no_fallback = dict(base)
    no_fallback["provider"] = {"sort": "price", "allow_fallbacks": False}
    res_fb = validate_blueprint(no_fallback)
    assert res_fb.ok is False
    assert any("allow_fallbacks" in err for err in res_fb.errors)

    tee_conflict = dict(base)
    tee_conflict["routing_mode"] = "tee"
    res_tee = validate_blueprint(tee_conflict)
    assert res_tee.ok is False
    assert any("routing_mode" in err for err in res_tee.errors)

    capped = dict(base)
    capped["budget_cap_usd"] = 0.000001
    res_cap = validate_blueprint(capped)
    assert res_cap.ok is False
    assert any("budget_cap_usd" in err for err in res_cap.errors)


def test_strict_types_additional_props_descriptions_and_no_overwrite(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Reject bool and float max_turns / max_tokens
    base = compile_blueprint(_pr_triage_fixture()).blueprint.to_dict()
    for bad_turns in (True, 5.9, "3"):
        mutated = dict(base)
        mutated["max_turns"] = bad_turns
        assert validate_blueprint(mutated).ok is False

    # Enforce additionalProperties=False during execute_blueprint
    bp = compile_blueprint(_pr_triage_fixture()).blueprint

    def extra_field_transport(_payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "verdict": "ready",
                                "summary": "ok",
                                "risk_findings": [],
                                "undeclared_field": "nope",
                            }
                        )
                    }
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10},
        }

    extra_res = execute_blueprint(
        bp,
        {"pr": 2},
        client_fn=extra_field_transport,
        jev_evaluator=lambda _g, _o: {"score": 0.99},
    )
    assert extra_res["ok"] is False
    assert extra_res["receipt"]["output_schema_ok"] is False
    assert extra_res["dissolved"] is True

    # Preserve distinct descriptions & auto-generated blueprint IDs
    bp_a = compile_blueprint({"title": "Billing Chore", "description": "Sum invoices in EUR."}).blueprint
    bp_b = compile_blueprint({"title": "Billing Chore", "description": "Count refunds by client."}).blueprint
    assert "Sum invoices in EUR." in bp_a.system_prompt
    assert "Count refunds by client." in bp_b.system_prompt
    assert bp_a.blueprint_id != bp_b.blueprint_id

    # Invalid compile --output must NOT overwrite an existing valid artifact
    existing = tmp_path / "existing.json"
    existing.write_text('{"keep": true}\n', encoding="utf-8")
    bad_spec = tmp_path / "bad_spec.json"
    bad_spec.write_text(
        json.dumps({"title": "Bad", "provider_sort": "latency"}),
        encoding="utf-8",
    )
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="cmd")
    register_distill_mind_parser(subparsers)
    args = parser.parse_args(
        ["distill-mind", "compile", "--input", str(bad_spec), "--output", str(existing)]
    )
    assert args.func(args) == 1
    _ = capsys.readouterr()
    assert json.loads(existing.read_text(encoding="utf-8")) == {"keep": True}


def test_reasoning_effort_not_forced_to_none_and_preserved_when_explicit() -> None:
    default_bp = compile_blueprint(_pr_triage_fixture()).blueprint
    assert default_bp.reasoning_effort is None
    default_dict = default_bp.to_dict()
    assert "reasoning_effort" not in default_dict
    assert "reasoning_effort" not in json.loads(default_bp.to_json())

    # Execution transport must not receive a forced reasoning payload when unset.
    seen_payloads: list[dict[str, Any]] = []

    def capture_transport(payload: dict[str, Any]) -> dict[str, Any]:
        seen_payloads.append(payload)
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "verdict": "ready",
                                "summary": "ok",
                                "risk_findings": [],
                            }
                        )
                    }
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10},
        }

    res = execute_blueprint(
        default_bp,
        {"pr": 7},
        client_fn=capture_transport,
        jev_evaluator=lambda _g, _o: {"score": 0.95},
    )
    assert res["ok"] is True
    assert "reasoning" not in seen_payloads[0]

    # Explicit non-default reasoning_effort is preserved end-to-end.
    explicit_spec = _pr_triage_fixture()
    explicit_spec["reasoning_effort"] = "high"
    explicit_bp = compile_blueprint(explicit_spec).blueprint
    assert explicit_bp.reasoning_effort == "high"
    assert explicit_bp.to_dict()["reasoning_effort"] == "high"
    assert explicit_bp.to_ephemeral_mind_spec().cartridge.reasoning_effort == "high"
    round_tripped = MicroMindBlueprintV1.from_json(explicit_bp.to_json())
    assert round_tripped.reasoning_effort == "high"
    rebuilt = MicroMindBlueprintV1.from_ephemeral_mind_spec(
        explicit_bp.to_ephemeral_mind_spec(),
        task_kind=explicit_bp.task_kind,
        jev_gates=explicit_bp.jev_gates,
    )
    assert rebuilt.reasoning_effort == "high"


def test_compile_honors_custom_name_goal_inputs_outputs_constraints() -> None:
    custom_spec: dict[str, Any] = {
        "name": "Invoice Duplicate Detector",
        "task_kind": "ci_triage",
        "goal": "Detect duplicate vendor invoices across nightly batch exports.",
        "inputs": [
            "invoice_batch_csv",
            {"name": "vendor_allowlist", "type": "array"},
        ],
        "outputs": {
            "duplicates": {"type": "array", "items": {"type": "string"}},
            "risk_level": ["low", "medium", "high"],
            "summary": "string",
        },
        "constraints": [
            "Never auto-approve amounts above 10000.",
            "Cite exact invoice_id values.",
        ],
    }

    receipt = compile_blueprint(custom_spec)
    bp = receipt.blueprint
    bp_dict = bp.to_dict()

    assert receipt.validation.ok is True
    assert bp.title == "Invoice Duplicate Detector"
    assert bp.name == "Invoice Duplicate Detector"
    assert bp_dict["title"] == "Invoice Duplicate Detector"
    assert bp_dict["name"] == "Invoice Duplicate Detector"
    assert bp.title != "Ci Triage"
    assert "reasoning_effort" not in bp_dict
    assert "Detect duplicate vendor invoices across nightly batch exports." in bp.system_prompt
    assert "invoice_batch_csv" in bp.system_prompt
    assert "vendor_allowlist" in bp.system_prompt
    assert "Never auto-approve amounts above 10000." in bp.system_prompt
    assert "Cite exact invoice_id values." in bp.system_prompt

    assert bp.output_schema["type"] == "object"
    props = bp.output_schema["properties"]
    assert {"duplicates", "risk_level", "summary"} <= props.keys()
    assert len(props) == 3
    assert bp.output_schema["properties"]["risk_level"] == {
        "type": "string",
        "enum": ["low", "medium", "high"],
    }
    assert bp.output_schema["properties"]["summary"] == {"type": "string"}
    assert bp.output_schema["additionalProperties"] is False


def test_normalize_outputs_supports_list_and_full_json_schema() -> None:
    list_bp = compile_blueprint(
        {
            "name": "Flake Summarizer",
            "goal": "Group flaky tests by signature.",
            "outputs": ["root_cause", "fix_plan"],
        }
    ).blueprint
    assert {"root_cause", "fix_plan"} <= list_bp.output_schema["properties"].keys()
    assert list_bp.output_schema["required"] == ["root_cause", "fix_plan"]
    assert list_bp.specialty == "flake-summarizer"

    schema_obj = {
        "type": "object",
        "properties": {"score": {"type": "number"}},
        "required": ["score"],
    }
    schema_bp = compile_blueprint(
        {
            "name": "Score Emitter",
            "goal": "Emit a calibrated score.",
            "outputs": schema_obj,
        }
    ).blueprint
    assert schema_bp.output_schema == schema_obj


def test_compile_cli_end_to_end_preserves_custom_spec_and_omits_reasoning_effort_none(
    tmp_path: Path,
) -> None:
    spec_path = tmp_path / "custom_spec.json"
    spec_path.write_text(
        json.dumps(
            {
                "name": "Release Note Verifier",
                "goal": "Cross-check changelog bullets against merged commit titles.",
                "inputs": ["changelog_md", "merged_commits_json"],
                "outputs": {
                    "verified": "boolean",
                    "missing_entries": {"type": "array", "items": {"type": "string"}},
                },
                "constraints": ["Report exact commit SHAs for every gap."],
            }
        ),
        encoding="utf-8",
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "distill-mind",
            "compile",
            "--input",
            str(spec_path),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    out = json.loads(proc.stdout)
    bp = out["blueprint"]

    assert out["validation"]["ok"] is True
    assert "reasoning_effort" not in bp
    assert bp["title"] == "Release Note Verifier"
    assert bp["name"] == "Release Note Verifier"
    assert "Ci Triage" not in bp["title"]
    assert "Cross-check changelog bullets against merged commit titles." in bp["system_prompt"]
    assert "changelog_md" in bp["system_prompt"]
    assert "merged_commits_json" in bp["system_prompt"]
    assert "Report exact commit SHAs for every gap." in bp["system_prompt"]
    assert {"verified", "missing_entries"} <= bp["output_schema"]["properties"].keys()
    assert bp["output_schema"]["properties"]["verified"] == {"type": "boolean"}
