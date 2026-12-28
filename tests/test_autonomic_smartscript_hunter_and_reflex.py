"""Behavioral, perturbation, recursive-composition, and airgap tests for REV-82."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess

import pytest

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID, OPENROUTER_DEEPSEEK_V41_1214_MODEL
import fractalpus.commands as fractalpus_commands
from fractalpus.smartscripts_hunter import (
    ComposableRegistry,
    ComposableTool,
    LabeledOutcome,
    RegistryValidationError,
    ToolEvent,
    build_hybrid_smartscript_v2,
    evaluate_window,
    record_gravity_well_response,
    rollback_node,
    scan_repo,
    scrub_secrets,
    synthesize_from_scan,
    tune_node,
)


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(path), check=True)
    (path / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    subprocess.run(["git", "add", "pyproject.toml"], cwd=str(path), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "feat(core): initial repo"], cwd=str(path), check=True)


def test_composition_reflex_synthesizes_hybrid_dag_and_nests_second_tool(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    reg = ComposableRegistry(repo)

    events_a = [
        ToolEvent(
            tool="pytest",
            action="run_unit_suite",
            pattern_key="lint-and-test-slice",
            inputs={"target": f"tests/mod_{i}.py"},
            duration_ms=1200.0,
            llm_tokens_est=2500,
            parallel_group="fanout_1",
        )
        for i in range(3)
    ]
    decision_a = evaluate_window(events_a, repo_root=repo, registry=reg)
    assert decision_a.action == "compose_now"
    assert decision_a.gate_outcome == "act"
    assert decision_a.matched_tool_id is not None
    assert decision_a.synthesized_tool is not None
    dag_a = decision_a.nested_dag
    assert dag_a is not None
    assert dag_a["schema_version"] == "smartscript.v2"

    # Verify det + uncapped OpenRouter :floor + calibrated Jev 1.16.0 node blend
    by_kind = {n["kind"]: n for n in dag_a["nodes"]}
    assert "det" in by_kind
    assert "embedded_s2" in by_kind
    assert "jev_s1" in by_kind

    s2_node = by_kind["embedded_s2"]
    assert s2_node["model"] == f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"
    assert s2_node["provider"] == {"sort": "price"}
    for banned in ("max_tokens", "max_completion_tokens", "max_usd", "usd_cap", "cost_cap_usd"):
        assert banned not in s2_node
    assert s2_node.get("effort") != "none"

    jev_node = by_kind["jev_s1"]
    assert jev_node["model"] == HOSTED_JEV_MODEL_ID
    assert jev_node["trigger"] == "on_artifact"
    assert all(q["type"] in {"noul", "choice", "score", "box"} for q in jev_node["questions"])

    # Reuse path: same intent immediately returns reuse_existing
    reuse = evaluate_window(events_a[:1], repo_root=repo, registry=reg)
    assert reuse.action == "reuse_existing"
    assert reuse.matched_tool_id == decision_a.matched_tool_id
    assert reuse.invocation

    # Recursive nesting: a second tool composes Tool A via immutable ref
    events_b = [
        ToolEvent(
            tool="ci",
            action="verify_release",
            pattern_key="release-gate-with-slice",
            inputs={"target": f"pkg_{i}"},
            duration_ms=1500.0,
            llm_tokens_est=3000,
        )
        for i in range(3)
    ]
    decision_b = evaluate_window(events_b, repo_root=repo, registry=reg)
    assert decision_b.action == "compose_now"
    assert decision_b.synthesized_tool is not None
    ref_a = reg.compose_ref(decision_a.matched_tool_id)
    assert ref_a in decision_b.synthesized_tool["composes"]
    call_nodes = [n for n in decision_b.nested_dag["nodes"] if n["kind"] == "call"]
    assert any(n["ref"] == ref_a for n in call_nodes)


def test_registry_rejects_banned_caps_and_cycles(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    reg = ComposableRegistry(repo)

    bad_dag = build_hybrid_smartscript_v2("bad-cap", "desc", "pat")
    for n in bad_dag["nodes"]:
        if n["kind"] == "embedded_s2":
            n["max_tokens"] = 512
    with pytest.raises(RegistryValidationError):
        reg.register(ComposableTool(tool_id="bad-cap", description="desc", dag=bad_dag))

    bad_effort_dag = build_hybrid_smartscript_v2("bad-effort", "desc", "pat")
    for n in bad_effort_dag["nodes"]:
        if n["kind"] == "embedded_s2":
            n["effort"] = "none"
    with pytest.raises(RegistryValidationError):
        reg.register(ComposableTool(tool_id="bad-effort", description="desc", dag=bad_effort_dag))

    bad_provider_dag = build_hybrid_smartscript_v2("bad-prov", "desc", "pat")
    for n in bad_provider_dag["nodes"]:
        if n["kind"] == "embedded_s2":
            n["provider"] = {"sort": "throughput"}
    with pytest.raises(RegistryValidationError):
        reg.register(ComposableTool(tool_id="bad-prov", description="desc", dag=bad_provider_dag))

    # Cycle detection: tool-a -> tool-b -> tool-a
    tool_a = ComposableTool(
        tool_id="tool-a",
        description="a",
        dag=build_hybrid_smartscript_v2("tool-a", "a", "pa"),
    )
    reg.register(tool_a)
    tool_b = ComposableTool(
        tool_id="tool-b",
        description="b",
        dag=build_hybrid_smartscript_v2("tool-b", "b", "pb"),
        composes=(tool_a.immutable_ref,),
    )
    reg.register(tool_b)
    with pytest.raises(RegistryValidationError, match="cycle"):
        reg.register(
            ComposableTool(
                tool_id="tool-a",
                description="a2",
                dag=build_hybrid_smartscript_v2("tool-a", "a2", "pa"),
                composes=(tool_b.immutable_ref,),
            )
        )


def test_jev_tuner_blocks_cosmetic_node_and_promotes_calibrated_node(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    node_def = {
        "id": "gate_node",
        "kind": "jev_s1",
        "model": HOSTED_JEV_MODEL_ID,
        "questions": [
            {
                "id": "is_safe",
                "type": "noul",
                "instructions": "Is the change safe to apply?",
                "criteria": {"true": "Safe.", "false": "Unsafe."},
                "threshold": 0.85,
            }
        ],
    }
    outcomes = [
        LabeledOutcome(node_id="gate_node", case_id="c1", predicted_prob=0.90, actual_label=True),
        LabeledOutcome(
            node_id="gate_node",
            case_id="c2",
            predicted_prob=0.60,
            actual_label=True,
            prevented_failure=True,
        ),
        LabeledOutcome(
            node_id="gate_node",
            case_id="c3",
            predicted_prob=0.58,
            actual_label=True,
            prevented_failure=True,
        ),
        LabeledOutcome(node_id="gate_node", case_id="c4", predicted_prob=0.15, actual_label=False),
        LabeledOutcome(node_id="gate_node", case_id="c5", predicted_prob=0.20, actual_label=False),
    ]

    # Cosmetic evaluator always returns the same label regardless of PASS/FAIL/CANNOT_TELL
    cosmetic = tune_node(
        node_def,
        outcomes,
        repo_root=repo,
        perturbation_evaluator=lambda _n, _s: {"decision": "proceed"},
    )
    assert cosmetic["perturbation"]["sensitive"] is False
    assert cosmetic["perturbation"]["reason"] == "non_perturbing_cosmetic_node"
    assert cosmetic["promoted"] is False

    # Sensitive evaluator flips downstream behavior across PASS / FAIL / CANNOT_TELL
    def _sensitive_eval(_n: dict, state: dict) -> dict:
        v = state.get("verdict")
        if v == "PASS":
            return {"decision": "proceed"}
        if v == "FAIL":
            return {"decision": "block"}
        return {"decision": "escalate"}

    tuned = tune_node(
        node_def,
        outcomes,
        repo_root=repo,
        perturbation_evaluator=_sensitive_eval,
    )
    assert tuned["perturbation"]["sensitive"] is True
    assert tuned["promoted"] is True
    new_thresh = tuned["tuned_snapshot"]["questions"][0]["threshold"]
    assert new_thresh < 0.85
    assert Path(tuned["receipt_path"]).is_file()

    rolled = rollback_node("gate_node", repo)
    assert rolled["ok"] is True
    assert rolled["restored_snapshot"]["questions"][0]["threshold"] == 0.85


def test_hunter_airgap_repo_isolation_secret_scrub_and_upstream_export(tmp_path: Path) -> None:
    repo = tmp_path / "target_repo"
    other_repo = tmp_path / "other_repo"
    _init_git_repo(repo)
    other_repo.mkdir()

    # Fake multi-harness logs inside repo-local dirs with a foreign-repo entry and a secret
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    claude_dir = repo / ".claude"
    claude_dir.mkdir(parents=True)
    codex_dir = repo / ".codex"
    codex_dir.mkdir(parents=True)

    fake_secret = "sk-" + "proj1234567890abcdefghijklmnop"
    (ops_dir / "trajectories.wal.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"repo_root": str(repo), "command": f"pytest -q tests/ --token {fake_secret}"}),
                json.dumps({"repo_root": str(repo), "command": "pytest -q tests/unit"}),
                json.dumps({"repo_root": str(other_repo), "command": "cargo test --workspace"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (claude_dir / "session.log").write_text("ruff check fractalpus/\nruff check tests/\n", encoding="utf-8")
    (codex_dir / "trace.jsonl").write_text(
        json.dumps({"cwd": str(repo), "command": "pytest -q tests/integration"}) + "\n",
        encoding="utf-8",
    )

    report = scan_repo(repo)
    assert "python" in report.stacks
    assert report.records_skipped_other_repo == 1
    assert report.secrets_redacted >= 1
    assert "ops_wal" in report.harnesses_seen
    assert "claude_code" in report.harnesses_seen
    assert "codex_cli" in report.harnesses_seen

    # Ensure secret never landed on disk
    scan_json = (repo / ".ops" / "smartscripts_hunter" / "latest_scan.json").read_text(encoding="utf-8")
    assert fake_secret not in scan_json
    assert "REDACTED" in scan_json

    # Synthesize & export upstream
    export_dir = tmp_path / "upstream_exports"
    synth = synthesize_from_scan(repo, report, min_count=2, export_upstream_dir=export_dir)
    assert synth["synthesized_count"] >= 1
    assert len(synth["exported_upstream"]) >= 1
    for exp_file in synth["exported_upstream"]:
        text = Path(exp_file).read_text(encoding="utf-8")
        assert fake_secret not in text

    # Airgap check: .git/info/exclude keeps all hunter artifacts out of git status
    # (ignore untracked .claude/.codex/.ops fixture dirs we manually created outside hunter defaults)
    exclude_text = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert ".ops/smartscripts_hunter/" in exclude_text
    assert ".ops/smartscripts/composable_registry.json" in exclude_text
    assert ".ops/smartscripts/jev_tuning/" in exclude_text

    # Test secret scrubber directly
    fake_ghp = "ghp_" + "1234567890abcdefghijklmnop"
    scrubbed, count = scrub_secrets(f"Bearer {fake_secret} GITHUB_TOKEN={fake_ghp}")
    assert count >= 1
    assert fake_secret not in scrubbed


def test_dropin_cli_cell_registers_and_runs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "cli_repo"
    _init_git_repo(repo)
    events_file = tmp_path / "events.json"
    events_file.write_text(
        json.dumps(
            [
                {"tool": "ruff", "action": "lint_check", "pattern_key": "ruff-lint-dir", "inputs": {"target": "src"}, "duration_ms": 900},
                {"tool": "ruff", "action": "lint_check", "pattern_key": "ruff-lint-dir", "inputs": {"target": "tests"}, "duration_ms": 950},
                {"tool": "ruff", "action": "lint_check", "pattern_key": "ruff-lint-dir", "inputs": {"target": "scripts"}, "duration_ms": 880},
            ]
        ),
        encoding="utf-8",
    )

    fractalpus_commands.discover_commands()
    spec = fractalpus_commands.get_command_spec("hunt-smartscripts")
    assert spec is not None
    assert spec.name == "hunt-smartscripts"

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    fractalpus_commands.register_all_commands(sub)

    args = parser.parse_args(
        ["hunt-smartscripts", "reflex-check", "--repo-root", str(repo), "--input", str(events_file), "--json"]
    )
    rc = spec.handler(args) if spec.handler else 2
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["action"] == "compose_now"
    assert out["gate_outcome"] == "act"
    assert out["gravity_well_challenge"]["active"] is True
    assert out["gravity_well_challenge"]["required_response"] == "pivot_or_justified_override"

    # Airgap: git status must remain completely clean after CLI ran
    git_status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    assert git_status.stdout.strip() == ""


def test_gravity_well_challenge_enforces_override_and_logs_ss31_telemetry(tmp_path: Path) -> None:
    repo = tmp_path / "gw_repo"
    _init_git_repo(repo)
    events = [
        ToolEvent(tool="cargo", action="check", pattern_key="cargo-check-crate", duration_ms=1000.0)
        for _ in range(3)
    ]
    decision = evaluate_window(events, repo_root=repo)
    assert decision.action == "compose_now"
    challenge = decision.gravity_well_challenge
    assert challenge is not None
    assert challenge["kind"] == "forced_metacognition_gravity_well"
    assert decision.matched_tool_id in challenge["prompt"]

    # justified_override without reason+expiry fails closed
    with pytest.raises(ValueError, match="reason"):
        record_gravity_well_response(repo, decision, response="justified_override", reason="one-off")

    logged = record_gravity_well_response(
        repo,
        decision,
        response="justified_override",
        reason="emergency hotfix before refactor",
        expiry="2027-01-15",
    )
    assert logged["prevented_adhoc_repeat"] is False
    telemetry_lines = Path(logged["telemetry_path"]).read_text(encoding="utf-8").splitlines()
    assert len(telemetry_lines) >= 2
    assert json.loads(telemetry_lines[0])["prevented_adhoc_repeat"] is True
    assert json.loads(telemetry_lines[-1])["expiry"] == "2027-01-15"
