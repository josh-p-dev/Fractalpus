"""Behavioral tests for Axis D chaos suite, crucible runner, MCP tools, and Actions bridge."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
try:
    import yaml  # type: ignore[import-untyped]
except ImportError:
    yaml = None

import pytest

from fractalpus.bridges.gh_actions_bridge import (
    DEFAULT_WORKFLOW_REL_PATH,
    WorkflowGenConfig,
    generate_gh_actions_workflow,
    validate_workflow_yaml,
    write_gh_actions_workflow,
)
from fractalpus.chaos.live_bus_fault_suite import (
    SCENARIO_IDS,
    BusChaosSuite,
    main as chaos_main,
    render_markdown_report,
    verify_report_chain,
)
from fractalpus.mcp_server.tools import (
    MCPToolError,
    call_tool,
    get_tool,
    list_tools,
    register_mcp_tool,
    unregister_mcp_tool,
    validate_safe_repo_path,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_crucible_runner():
    """Import scripts/crucible_v390_runner.py as a module."""
    script_path = REPO_ROOT / "scripts" / "crucible_v390_runner.py"
    spec = importlib.util.spec_from_file_location("crucible_v390_runner_under_test", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# 1. Axis D Live Bus Fault-Injection & Chaos Suite
# ---------------------------------------------------------------------------


def test_bus_chaos_suite_covers_all_scenarios_and_passes(tmp_path: Path) -> None:
    assert len(SCENARIO_IDS) > 0
    assert len(SCENARIO_IDS) == len(set(SCENARIO_IDS))
    suite = BusChaosSuite()
    report = suite.run_all(tmp_path / "sandbox")

    assert report.passed is True
    assert report.total_scenarios == len(SCENARIO_IDS)
    assert report.recovered_count == len(SCENARIO_IDS)
    assert report.failed_count == 0
    assert report.total_recovery_ms >= 0.0

    executed_ids = [r.scenario_id for r in report.receipts]
    assert executed_ids == list(SCENARIO_IDS)
    for receipt in report.receipts:
        assert receipt.recovered is True
        assert receipt.receipt_sha256
        assert receipt.invariants_preserved

    assert verify_report_chain(report) is True


def test_bus_chaos_suite_negative_control_fails_when_recovery_disabled(tmp_path: Path) -> None:
    suite = BusChaosSuite()
    report = suite.run_all(
        tmp_path / "neg_sandbox",
        scenarios=("http_429_rate_limit_backoff", "disk_pressure_fail_closed"),
        enable_recovery=False,
    )

    assert report.passed is False
    assert report.recovered_count == 0
    assert report.failed_count == 2
    assert all(r.recovered is False for r in report.receipts)
    # Chain integrity holds even for failed runs.
    assert verify_report_chain(report) is True


def test_bus_chaos_suite_rejects_unknown_scenario(tmp_path: Path) -> None:
    suite = BusChaosSuite()
    with pytest.raises(ValueError, match="Unknown chaos scenario"):
        suite.run_all(tmp_path / "sandbox", scenarios=("nonexistent_fault_scenario",))


def test_verify_report_chain_detects_tampering(tmp_path: Path) -> None:
    suite = BusChaosSuite()
    report = suite.run_all(
        tmp_path / "chain_sandbox",
        scenarios=("disk_pressure_fail_closed", "corrupt_shift_card_and_manifest"),
    )
    baseline_dict = report.to_dict()
    assert verify_report_chain(baseline_dict) is True

    # Tamper a receipt payload field without recomputing its hash.
    tampered_payload = json.loads(json.dumps(baseline_dict))
    tampered_payload["receipts"][0]["recovered"] = False
    assert verify_report_chain(tampered_payload) is False

    # Tamper a receipt digest directly.
    tampered_digest = json.loads(json.dumps(baseline_dict))
    tampered_digest["receipts"][0]["receipt_sha256"] = "0" * 64
    assert verify_report_chain(tampered_digest) is False

    # Tamper the overall chain hash.
    tampered_chain = json.loads(json.dumps(baseline_dict))
    tampered_chain["chain_sha256"] = "f" * 64
    assert verify_report_chain(tampered_chain) is False

    # Malformed receipts container.
    malformed = dict(baseline_dict)
    malformed["receipts"] = "not-a-list"
    assert verify_report_chain(malformed) is False


def test_render_markdown_report_contains_status_and_scenarios(tmp_path: Path) -> None:
    suite = BusChaosSuite()
    report = suite.run_all(
        tmp_path / "md_sandbox",
        scenarios=("disk_pressure_fail_closed", "http_404_missing_conversation_or_pr"),
    )
    markdown = render_markdown_report(report)

    assert "# Axis D Live Chaos Fault-Injection Report" in markdown
    assert "`PASS`" in markdown
    assert "verified: `True`" in markdown
    assert "`disk_pressure_fail_closed`" in markdown
    assert "`http_404_missing_conversation_or_pr`" in markdown


def test_chaos_cli_main_writes_receipt_and_markdown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir = tmp_path / "cli_out"
    exit_code = chaos_main(["--output-dir", str(out_dir), "--json"])
    assert exit_code == 0

    stdout = capsys.readouterr().out
    payload = json.loads(stdout)
    assert payload["passed"] is True
    assert payload["total_scenarios"] == len(SCENARIO_IDS)
    assert verify_report_chain(payload) is True

    receipt_path = out_dir / "axis_d_receipt.json"
    report_path = out_dir / "axis_d_report.md"
    assert receipt_path.is_file()
    assert report_path.is_file()

    saved_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert saved_receipt["chain_sha256"] == payload["chain_sha256"]
    assert verify_report_chain(saved_receipt) is True
    assert "# Axis D Live Chaos Fault-Injection Report" in report_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 2. Crucible Runner — Hard Privacy Rail & Dry-Run Survival Verdict
# ---------------------------------------------------------------------------


def test_crucible_privacy_rail_rejects_git_repos_and_worktrees(tmp_path: Path) -> None:
    runner = _load_crucible_runner()

    # Empty path rejected.
    with pytest.raises(ValueError, match="non-empty"):
        runner.validate_private_output_dir("")

    # Inside the current repository/worktree rejected.
    inside_repo = REPO_ROOT / ".ops" / "should_be_rejected"
    with pytest.raises(ValueError, match="Privacy rail violation"):
        runner.validate_private_output_dir(inside_repo, repo_root=REPO_ROOT)

    # Inside a directory containing a .git directory (normal repo).
    fake_repo = tmp_path / "fake_repo"
    (fake_repo / ".git").mkdir(parents=True)
    with pytest.raises(ValueError, match="Privacy rail violation"):
        runner.validate_private_output_dir(fake_repo / "nested" / "out", repo_root=REPO_ROOT)

    # Inside a directory containing a .git file (linked git worktree).
    fake_worktree = tmp_path / "fake_worktree"
    fake_worktree.mkdir(parents=True)
    (fake_worktree / ".git").write_text("gitdir: /some/repo/.git/worktrees/wt\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Privacy rail violation"):
        runner.validate_private_output_dir(fake_worktree / "artifacts", repo_root=REPO_ROOT)

    # CLI exits non-zero when pointed inside a git worktree.
    exit_code = runner.main(
        ["--dry-run", "--json", "--output-dir", str(fake_worktree / "cli_reject")]
    )
    assert exit_code != 0


def test_crucible_cli_dry_run_emits_survival_verdict_artifacts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = _load_crucible_runner()
    out_dir = tmp_path / "external_crucible_out"

    exit_code = runner.main(["--dry-run", "--json", "--output-dir", str(out_dir)])
    assert exit_code == 0

    stdout = capsys.readouterr().out
    summary = json.loads(stdout)
    assert summary["dry_run"] is True
    assert summary["receipt_sha256"]
    assert set(summary["axes_requested"]) == set(runner.CANONICAL_AXES)

    verdict_json_path = out_dir / "SURVIVAL_VERDICT.json"
    verdict_md_path = out_dir / "SURVIVAL_VERDICT.md"
    assert verdict_json_path.is_file()
    assert verdict_md_path.is_file()

    verdict_data = json.loads(verdict_json_path.read_text(encoding="utf-8"))
    allowed_verdicts = {
        "KEEP_LIVE",
        "FIX_NEEDED",
        "BORAX_COMPOST_CANDIDATE",
    }
    counts = verdict_data["summary_counts"]
    assert all(verdict in counts for verdict in allowed_verdicts)
    assert all(isinstance(counts[verdict], int) and counts[verdict] >= 0 for verdict in allowed_verdicts)
    assert verdict_data["receipt_sha256"]
    modules = verdict_data["modules"]
    assert len(modules) > 0
    assert sum(counts.values()) == len(modules)
    for mod in modules:
        assert mod["verdict"] in allowed_verdicts
        assert {"name", "category", "module_path", "importable", "verdict", "rationale"} <= set(
            mod.keys()
        )

    md_text = verdict_md_path.read_text(encoding="utf-8")
    assert "Survival-of-the-Fittest Verdict" in md_text
    assert "KEEP_LIVE" in md_text
    assert "FIX_NEEDED" in md_text
    assert "BORAX_COMPOST_CANDIDATE" in md_text


# ---------------------------------------------------------------------------
# 3. MCP Server Tools — Security Guards & Real Tool Dispatch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_path",
    [
        ".env",
        ".env.local",
        ".env.production",
        ".env.staging",
        "sub/.env. ",
        "sub/.env...",
        "secrets.json",
        "credentials.json",
        "server.pem",
        "private.key",
        ".ssh/id_rsa",
        ".aws/credentials",
        "README.md::$DATA",
        "notes.txt:hidden_stream",
        ".env::$DATA",
        "C:relative_escape.txt",
        "D:secret.json",
        "../outside.txt",
        "sub/../../outside.txt",
        "valid\x00evil.txt",
    ],
)
def test_mcp_validate_safe_repo_path_blocks_secrets_ads_and_traversal(
    tmp_path: Path, bad_path: str
) -> None:
    with pytest.raises(MCPToolError):
        validate_safe_repo_path(bad_path, tmp_path, allow_none=False)


def test_mcp_validate_safe_repo_path_allows_in_repo_and_none(tmp_path: Path) -> None:
    target = tmp_path / "fractalpus" / "ok.py"
    target.parent.mkdir(parents=True)
    target.write_text("# safe\n", encoding="utf-8")

    assert validate_safe_repo_path(None, tmp_path, allow_none=True) == tmp_path.resolve()
    assert validate_safe_repo_path("fractalpus/ok.py", tmp_path, allow_none=False) == target.resolve()
    with pytest.raises(MCPToolError):
        validate_safe_repo_path(None, tmp_path, allow_none=False)


def test_mcp_call_tool_real_invocations_and_error_handling(tmp_path: Path) -> None:
    tool_names = {entry["name"] for entry in list_tools()}
    assert "fractalpus_status" in tool_names
    assert "fractalpus_capabilities" in tool_names
    assert "fractalpus_exorcise" in tool_names
    assert "fractalpus_smartscript_run" in tool_names

    # Unknown tool rejected.
    with pytest.raises(MCPToolError, match="Unknown MCP tool"):
        call_tool("does_not_exist_tool", {}, repo_root=tmp_path)

    # Non-dict arguments rejected.
    with pytest.raises(MCPToolError, match="JSON object"):
        call_tool("fractalpus_status", ["bad"], repo_root=tmp_path)  # type: ignore[arg-type]

    # Path-like arguments are guarded before invoking handler.
    with pytest.raises(MCPToolError):
        call_tool("fractalpus_exorcise", {"subpath": "../outside"}, repo_root=tmp_path)
    with pytest.raises(MCPToolError):
        call_tool("fractalpus_exorcise", {"subpath": ".env::$DATA"}, repo_root=tmp_path)
    with pytest.raises(MCPToolError):
        call_tool("fractalpus_smartscript_run", {"store_dir": "C:relative"}, repo_root=tmp_path)

    # Real invocation of fractalpus_exorcise on a clean temp repo (read-only).
    (tmp_path / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
    exorcise_res = call_tool("fractalpus_exorcise", {"max_files": 20}, repo_root=tmp_path)
    assert exorcise_res["mode"] == "read_only_diagnosis"
    assert exorcise_res["mutated"] is False
    assert Path(exorcise_res["target_root"]).resolve() == tmp_path.resolve()

    # Real invocation of fractalpus_smartscript_run status & invalid mode.
    ss_status = call_tool(
        "fractalpus_smartscript_run",
        {"mode": "status", "store_dir": ".ops/smartscripts"},
        repo_root=tmp_path,
    )
    assert ss_status["mode"] == "status"

    with pytest.raises(MCPToolError, match="Unsupported SmartScript mode"):
        call_tool(
            "fractalpus_smartscript_run",
            {"skill_id": "demo", "mode": "destroy"},
            repo_root=tmp_path,
        )

    # Custom registration + call + unregistration lifecycle.
    custom_name = "test_temp_echo_tool"
    try:

        @register_mcp_tool(name=custom_name, description="Temporary echo tool for behavioral test")
        def _echo(args: dict, root: Path) -> dict:
            return {"echo": args.get("msg"), "root": str(root)}

        assert get_tool(custom_name) is not None
        res = call_tool(custom_name, {"msg": "ok"}, repo_root=tmp_path)
        assert res == {"echo": "ok", "root": str(tmp_path.resolve())}
    finally:
        assert unregister_mcp_tool(custom_name) is True
        assert get_tool(custom_name) is None


# ---------------------------------------------------------------------------
# 4. GitHub Actions Bridge — YAML Validity, Secret Scan & Injection Guards
# ---------------------------------------------------------------------------


def test_gh_actions_workflow_generation_is_valid_yaml_and_deterministic() -> None:
    cfg = WorkflowGenConfig(
        python_version="3.12",
        stacks=("python", "typescript"),
        enable_self_heal=True,
        fail_on_warn=True,
        workflow_name="Fractalpus Guard: CI #1",
    )
    first = generate_gh_actions_workflow(cfg)
    second = generate_gh_actions_workflow(cfg)
    assert first == second

    validation = validate_workflow_yaml(first)
    assert validation["valid"] is True
    assert validation["errors"] == []
    assert validation["parsed_with_pyyaml"] is (yaml is not None)
    assert "Fractalpus Guard: CI #1" in first
    assert "fractalpus-guard:" in first
    assert "self-healing-triage:" in first
    assert "--strict" in first

    if yaml is not None:
        parsed = yaml.safe_load(first)
        assert isinstance(parsed, dict)
        assert parsed["name"] == "Fractalpus Guard: CI #1"
        assert "fractalpus-guard" in parsed["jobs"]
        assert "self-healing-triage" in parsed["jobs"]

    no_heal = generate_gh_actions_workflow(WorkflowGenConfig(enable_self_heal=False))
    assert validate_workflow_yaml(no_heal)["valid"] is True
    assert "self-healing-triage:" not in no_heal
    if yaml is not None:
        parsed_no_heal = yaml.safe_load(no_heal)
        assert "self-healing-triage" not in parsed_no_heal["jobs"]


def test_gh_actions_validate_workflow_rejects_secret_patterns() -> None:
    base_yaml = generate_gh_actions_workflow()
    # Construct fake secret tokens dynamically so static scanners do not flag this test.
    fake_secrets = [
        "sk" + "-proj-" + "A1b2C3d4E5f6G7h8I9j0K1l2",
        "gho" + "_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4",
        "AK" + "IA" + "IOSFODNN7EXAMPLE",
        "AI" + "za" + "SyA" + "1234567890abcdef1234567890abcdef",
        "-----BEGIN " + "PRIVATE KEY-----",
    ]
    for token in fake_secrets:
        polluted = base_yaml + f"\n# leaked: {token}\n"
        result = validate_workflow_yaml(polluted)
        assert result["valid"] is False
        assert any("secret" in err.lower() for err in result["errors"])


@pytest.mark.parametrize(
    "kwargs",
    [
        {"workflow_name": "Bad\nInjected: true"},
        {"workflow_name": "Bad\r\nName"},
        {"workflow_name": "   "},
        {"python_version": "3.11\n- run: id"},
        {"python_version": "3.11; whoami"},
        {"install_spec": "fractalpus && rm -rf /"},
        {"install_spec": "fractalpus\n- run: evil"},
        {"stacks": ("python\n- evil",)},
    ],
)
def test_gh_actions_workflow_rejects_yaml_and_newline_injection(kwargs: dict) -> None:
    cfg = WorkflowGenConfig(**kwargs)
    with pytest.raises(ValueError):
        generate_gh_actions_workflow(cfg)


def test_write_gh_actions_workflow_rejects_path_traversal_and_writes_safely(
    tmp_path: Path,
) -> None:
    outside = tmp_path.parent / "escaped_workflow.yml"
    for bad_out in (
        "../escaped_workflow.yml",
        ".github/workflows/../../../escaped_workflow.yml",
        str(outside),
        "C:relative_workflow.yml",
        "bad\x00name.yml",
    ):
        with pytest.raises(ValueError):
            write_gh_actions_workflow(tmp_path, out_path=bad_out)

    result = write_gh_actions_workflow(tmp_path)
    expected_path = (tmp_path / DEFAULT_WORKFLOW_REL_PATH).resolve()
    assert result["written"] is True
    assert Path(result["path"]).resolve() == expected_path
    assert result["validation"]["valid"] is True
    assert expected_path.is_file()
    written_text = expected_path.read_text(encoding="utf-8")
    assert validate_workflow_yaml(written_text)["valid"] is True
    assert WorkflowGenConfig().workflow_name in written_text
    if yaml is not None:
        parsed = yaml.safe_load(written_text)
        assert isinstance(parsed, dict)
        assert parsed.get("name") == WorkflowGenConfig().workflow_name
        assert len(parsed) > 0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"workflow_name": "Tab\tInName"},
        {"workflow_name": "Null\x00Byte"},
        {"workflow_name": "CR\rOnly"},
        {"python_version": "3.11\x00"},
        {"python_version": "3.11\t"},
        {"install_spec": "fractalpus\x07"},
        {"stacks": ("python\tbad",)},
        {"stacks": ("python\r\n",)},
        {"stacks": ("python\x00",)},
    ],
)
def test_gh_actions_workflow_rejects_all_ascii_control_chars(kwargs: dict) -> None:
    cfg = WorkflowGenConfig(**kwargs)
    with pytest.raises(ValueError):
        generate_gh_actions_workflow(cfg)


def test_gh_actions_validate_workflow_stdlib_fallback_without_pyyaml(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "yaml", None)

    valid_yaml = generate_gh_actions_workflow()
    ok_res = validate_workflow_yaml(valid_yaml)
    assert ok_res["valid"] is True
    assert ok_res["parsed_with_pyyaml"] is False

    # Injected indented mapping line under scalar mapping `name:`.
    injected_under_scalar = valid_yaml.replace(
        "name: Fractalpus Guard & Self-Healing Triage",
        "name: Bad\n  injected: true",
        1,
    )
    res_injected = validate_workflow_yaml(injected_under_scalar)
    assert res_injected["valid"] is False
    assert res_injected["parsed_with_pyyaml"] is False

    # Orphan mis-indented dedent.
    orphan_dedent = "name: Ok\non:\n    push:\n  orphan: true\njobs:\n  a:\n    runs-on: ubuntu-latest\n"
    res_orphan = validate_workflow_yaml(orphan_dedent)
    assert res_orphan["valid"] is False

    # Forbidden ASCII control character (BEL).
    with_ctrl = valid_yaml.replace("jobs:", "jobs:\x07", 1)
    res_ctrl = validate_workflow_yaml(with_ctrl)
    assert res_ctrl["valid"] is False

    # Invalid top-level list item.
    bad_top_list = valid_yaml + "\n- stray_item\n"
    res_top_list = validate_workflow_yaml(bad_top_list)
    assert res_top_list["valid"] is False


def test_mcp_memory_query_behavior_and_security(tmp_path: Path) -> None:
    assert any(t["name"] == "fractalpus_memory_query" for t in list_tools())

    # Absent .ops/ directory returns a graceful empty payload.
    empty_res = call_tool("fractalpus_memory_query", {"query": "crucible"}, repo_root=tmp_path)
    assert empty_res["ops_present"] is False
    assert empty_res["matches"] == []
    assert empty_res["count"] == 0

    # Populate .ops/ with legitimate memory/scar files plus a forbidden .env decoy.
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "CURRENT.md").write_text("# Live\nCrucible sentinel memory note\n", encoding="utf-8")
    (ops_dir / ".env").write_text("SECRET_KEY=crucible_sentinel_do_not_leak\n", encoding="utf-8")

    found = call_tool(
        "fractalpus_memory_query",
        {"query": "crucible sentinel", "max_results": 5},
        repo_root=tmp_path,
    )
    assert found["ops_present"] is True
    assert found["count"] == 1
    matched_paths = [entry["path"].replace("\\", "/") for entry in found["matches"]]
    assert matched_paths == [".ops/CURRENT.md"]
    assert "do_not_leak" not in json.dumps(found)

    # Invalid max_results fails closed.
    for bad_max in (0, -3, True):
        with pytest.raises(MCPToolError, match="max_results"):
            call_tool("fractalpus_memory_query", {"max_results": bad_max}, repo_root=tmp_path)

    # Traversal / secret / drive-relative ops_dir values fail closed.
    for bad_ops in ("../outside", ".env", "C:relative"):
        with pytest.raises(MCPToolError):
            call_tool("fractalpus_memory_query", {"ops_dir": bad_ops}, repo_root=tmp_path)

