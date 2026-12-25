"""Behavioral E2E tests for the Workflow-to-Hybrid-SmartScript Compiler (#2120)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.commands import discover_commands
from fractalpus.commands.ss_compile_cmd import COMMAND_SPEC, register_parser
from fractalpus.smartscripts.dag import (
    PLAN_SCHEMA_VERSION,
    DagPlan,
    DagValidationError,
)
from fractalpus.smartscripts.workflow_compiler import (
    TierBBlockedStepError,
    compile_workflow_from_traces,
    compile_workflow_spec,
    evaluate_semantic_drift,
    is_tier_b_blocked_step,
    load_workflow_spec,
)


def test_trace_mining_e2e_extracts_subplaybook_rollback_and_redacts_secrets(
    tmp_path: Path,
) -> None:
    """Mine synthetic .ops/ JSONL traces into a validated smartscript.v2 DAG."""
    traces = tmp_path / "ops_traces.jsonl"
    # Build synthetic secret-looking strings dynamically to keep repo hygiene clean
    fake_api_val = "sk-" + "1234567890abcdef"
    fake_home = "C:/" + "Users/" + "alice/projects/app"
    records = [
        # Session 1
        {"session_id": "s1", "command": f"git status --short {fake_home}", "exit_code": 0},
        {"session_id": "s1", "command": "pytest -q tests/unit", "exit_code": 0},
        {
            "session_id": "s1",
            "command": f"git commit -m 'sync' # API_KEY={fake_api_val}",
            "exit_code": 0,
            "rollback_cmd": "git reset --soft HEAD~1",
        },
        # Session 2 (repeats git status + pytest -> mined into SubPlaybookAnchor)
        {"session_id": "s2", "command": f"git status --short {fake_home}", "exit_code": 0},
        {"session_id": "s2", "command": "pytest -q tests/unit", "exit_code": 0},
        {
            "session_id": "s2",
            "command": f"git commit -m 'sync' # API_KEY={fake_api_val}",
            "exit_code": 0,
            "rollback_cmd": "git reset --soft HEAD~1",
        },
        # Tier-B destructive command in trace must be filtered out fail-closed
        {"session_id": "s2", "command": "rm -rf /important", "exit_code": 0},
    ]
    traces.write_text(
        "\n".join(json.dumps(r) for r in records) + "\n",
        encoding="utf-8",
    )

    result = compile_workflow_from_traces(traces, name="ci_sync", min_occurrences=2)
    assert result.plan.schema_version == PLAN_SCHEMA_VERSION

    # Round-trip through DagPlan.from_dict validates DAG + topological sort
    roundtrip = DagPlan.from_dict(result.plan.to_dict())
    assert roundtrip.canonical_hash() == result.canonical_hash
    assert len(roundtrip.topo_order) == len(roundtrip.nodes)

    # Shared sub-sequence extracted into SubPlaybookAnchor + call node
    assert len(result.sub_playbook_anchors) == 1
    assert len(result.sub_playbooks) == 1
    assert any(n.kind == "call" for n in result.plan.nodes)

    # Mutating commit step has rollback_guard attached (either in main plan or sub-playbook)
    all_nodes = list(result.plan.nodes) + [
        n for sp in result.sub_playbooks.values() for n in sp.nodes
    ]
    commit_nodes = [
        n for n in all_nodes if n.kind == "det" and "git commit" in n.spec.get("command", "")
    ]
    assert commit_nodes, "Expected mutating git commit node"
    assert commit_nodes[0].spec["rollback_guard"]["rollback_cmd"] == "git reset --soft HEAD~1"

    # Tier-B step recorded as blocked and excluded from compiled DAG JSON
    assert len(result.tier_b_blocked) == 1
    serialized = result.to_json()
    assert fake_api_val not in serialized
    assert "alice" not in serialized
    assert "rm -rf" not in result.plan.to_json()


def test_declarative_json_and_yaml_compilation_determinism_and_g9(tmp_path: Path) -> None:
    """Compile equivalent JSON and YAML specs; verify hash determinism and G9 compliance."""
    json_spec_path = tmp_path / "release.json"
    yaml_spec_path = tmp_path / "release.yaml"

    spec_dict = {
        "name": "release_check",
        "drift_escalation": True,
        "steps": [
            {
                "id": "lint",
                "kind": "det",
                "command": "ruff check fractalpus",
                "idempotent": True,
            },
            {
                "id": "apply_tag",
                "kind": "det",
                "command": "git tag v1.0.0",
                "mutating": True,
                "rollback_cmd": "git tag -d v1.0.0",
            },
        ],
    }
    json_spec_path.write_text(json.dumps(spec_dict), encoding="utf-8")
    yaml_spec_path.write_text(
        """
# Release check workflow
name: release_check
drift_escalation: true
steps:
  - id: lint
    kind: det
    command: ruff check fractalpus
    idempotent: true
  - id: apply_tag
    kind: det
    command: git tag v1.0.0
    mutating: true
    rollback_cmd: git tag -d v1.0.0
""".lstrip(),
        encoding="utf-8",
    )

    res_json = compile_workflow_spec(load_workflow_spec(json_spec_path))
    res_yaml = compile_workflow_spec(load_workflow_spec(yaml_spec_path))
    assert res_json.canonical_hash == res_yaml.canonical_hash
    assert any(n.kind == "jev_s1" for n in res_yaml.plan.nodes)
    assert any(n.kind == "escalate_s2" for n in res_yaml.plan.nodes)

    # G9 compliance: timer-triggered jev_s1 must fail closed via DagValidationError
    bad_spec = {
        "name": "bad_timer_workflow",
        "steps": [
            {
                "id": "bad_jev",
                "kind": "jev_s1",
                "wire_type": "choice",
                "trigger": "cron",
                "interval_s": 60,
            }
        ],
    }
    with pytest.raises(DagValidationError, match="G9"):
        compile_workflow_spec(bad_spec)


def test_tier_b_safety_gate_blocks_destructive_payment_and_credential_steps() -> None:
    """Verify destructive, payment, and credential steps are blocked fail-closed."""
    dangerous_commands = [
        "git push --force origin main",
        "stripe checkout --charge-card",
        "gh auth login --with-token",
    ]
    for cmd in dangerous_commands:
        blocked, reason = is_tier_b_blocked_step(cmd)
        assert blocked is True, f"Expected Tier-B block for {cmd!r}"
        assert reason

        with pytest.raises(TierBBlockedStepError):
            compile_workflow_spec(
                {"name": "unsafe", "steps": [{"id": "s1", "kind": "det", "command": cmd}]}
            )


def test_unkeyed_and_keyed_parity_and_ssot_pricing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify clean deterministic fallback when JEV_API_KEY='' and SSOT ledger constants."""
    monkeypatch.setenv("JEV_API_KEY", "")
    unkeyed = evaluate_semantic_drift(
        expected_summary="all tests pass",
        observed_summary="1 test failed",
        live=True,
    )
    assert unkeyed["status"] == "deterministic_fallback"
    assert unkeyed["hosted_jev_called"] is False
    assert unkeyed["estimated_cost_usd"] == 0.0
    assert unkeyed["verdict"] == "escalate"
    assert unkeyed["model"] == HOSTED_JEV_MODEL_ID
    assert unkeyed["endpoint"] == HOSTED_JEV_ENDPOINT
    assert unkeyed["pricing_basis"] == HOSTED_JEV_PRICING_BASIS

    # Dry-run with key uses SSOT estimate_hosted_jev_cost_usd
    monkeypatch.setenv("JEV_API_KEY", "test-dry-run-key")
    keyed_dry = evaluate_semantic_drift(
        expected_summary="all tests pass",
        observed_summary="all tests pass",
        live=False,
    )
    assert keyed_dry["status"] == "dry_run"
    assert keyed_dry["verdict"] == "proceed"
    assert keyed_dry["estimated_cost_usd"] == estimate_hosted_jev_cost_usd(
        max(1, (len("all tests pass") * 2) // 4),
        0,
    )


def test_cli_ss_compile_discovery_and_e2e_flags(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify ss-compile self-registers in fractalpus.commands and executes --from-spec/--from-traces."""
    registry = discover_commands(reload=True)
    assert "ss-compile" in registry
    assert registry["ss-compile"].name == COMMAND_SPEC.name
    assert "smartscript-compile" in registry["ss-compile"].aliases

    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command", required=True)
    register_parser(sub)

    spec_file = tmp_path / "wf.yaml"
    spec_file.write_text(
        "name: cli_demo\nsteps:\n  - id: check\n    command: pytest -q\n",
        encoding="utf-8",
    )
    out_file = tmp_path / "compiled.json"

    args = parser.parse_args(
        ["ss-compile", "--from-spec", str(spec_file), "--out", str(out_file), "--json"]
    )
    rc = args.func(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["plan_id"] == "cli_demo"
    assert out_file.is_file()

    # Also test --from-traces --validate-only --json
    trace_file = tmp_path / "t.jsonl"
    trace_file.write_text(
        "\n".join(
            [
                json.dumps({"session_id": "a", "command": "pytest -q", "exit_code": 0}),
                json.dumps({"session_id": "b", "command": "pytest -q", "exit_code": 0}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    args_t = parser.parse_args(
        ["ss-compile", "--from-traces", str(trace_file), "--validate-only", "--json"]
    )
    rc_t = args_t.func(args_t)
    assert rc_t == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["ok"] is True
    assert receipt["schema_version"] == PLAN_SCHEMA_VERSION
