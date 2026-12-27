"""Behavioral integration tests for MG06: cli_cells, subpackage_wiring_coverage, and octopus_ledger_tools."""

from __future__ import annotations

import argparse
import ast
import json
import shutil
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import cli_cells
from fractalpus.commands.cli_cells import doctor_checks_cell
from fractalpus.effective_work import (
    evaluate_decision_effect_gates,
    load_integration_backlog,
    upsert_integration_backlog,
)
from fractalpus.mcp_server import octopus_ledger_tools
from fractalpus.mcp_server.tools import MCPToolError
from fractalpus.octopus_ledger.emitter import read_ledger_events, record_organ_activation
from fractalpus.organ_probes import get_organ_probe_registry
from fractalpus.organ_probes._common import OrganProbeContext
from fractalpus.organ_probes.subpackage_wiring_coverage import (
    audit_subpackage_wiring_coverage,
    sync_wiring_coverage_to_integration_backlog,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

CLI_CELL_NON_PRIVATE_TARGETS: tuple[str, ...] = (
    "contrib_ship_cell",
    "doctor_caps_cell",
    "doctor_checks_cell",
    "install_status_cell",
    "jev_ci_peer_cell",
    "ops_rsi_cell",
    "passthrough_cell",
    "team_cell",
)

ALL_CLI_CELL_TARGETS: tuple[str, ...] = (
    "_doctor_checks_extra",
    *CLI_CELL_NON_PRIVATE_TARGETS,
)


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def _collect_runtime_ast_imports_and_loads(py_path: Path) -> tuple[set[str], set[str]]:
    """Return (imported_names, loaded_name_refs) excluding TYPE_CHECKING-only blocks."""
    source = py_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(py_path))

    imported: set[str] = set()
    loaded_refs: set[str] = set()

    def _walk(node: ast.AST) -> None:
        if isinstance(node, ast.If) and _is_type_checking_if(node):
            for child in node.orelse:
                _walk(child)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.asname or alias.name.split(".")[-1])
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                imported.add(alias.asname or alias.name)
                imported.add(alias.name)
                if mod:
                    imported.add(f"{mod}.{alias.name}")
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            loaded_refs.add(node.id)
        for child in ast.iter_child_nodes(node):
            _walk(child)

    _walk(tree)
    return imported, loaded_refs


def _emit_verified_effect(
    ops_dir: Path,
    organ_id: str,
    *,
    consumer_id: str,
    claimed_state: str = "EFFECTIVE",
    provenance: str = "live_execution",
    mechanism: str = "runtime.default_loop",
    extra_effect: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "claimed_state": claimed_state,
        "provenance": provenance,
        "behavioral_delta": {
            "changed": True,
            "certified_by": consumer_id,
            "summary": f"Verified {claimed_state} effect for {organ_id}",
        },
    }
    if extra_effect:
        effect.update(extra_effect)
    return record_organ_activation(
        organ_id,
        phase="runtime",
        invoked=True,
        effective=True,
        provenance=provenance,
        ops_dir=ops_dir,
        decision_contract={
            "schema_version": "DecisionContractV1",
            "producer_id": organ_id,
            "identified_consumer": consumer_id,
            "activation_mechanism": mechanism,
            "default_on": True,
            "provenance": provenance,
        },
        decision_effect=effect,
    )


def _create_synthetic_wiring_repo(root: Path) -> Path:
    """Create a minimal repo exercising wired, unwired, and CLI-only subpackages."""
    pkg = root / "fractalpus"
    (pkg / "wired_organ").mkdir(parents=True)
    (pkg / "unwired_organ").mkdir(parents=True)
    (pkg / "cli_only_organ").mkdir(parents=True)
    (root / "scripts").mkdir(parents=True)
    (root / ".ops").mkdir(parents=True)

    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "cli.py").write_text(
        "from fractalpus.wired_organ import core\n"
        "\n"
        "def main() -> int:\n"
        "    return core.run()\n",
        encoding="utf-8",
    )
    (pkg / "wired_organ" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "wired_organ" / "core.py").write_text(
        "def run() -> int:\n    return 0\n",
        encoding="utf-8",
    )
    (pkg / "unwired_organ" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "unwired_organ" / "core.py").write_text(
        "def idle() -> int:\n    return 0\n",
        encoding="utf-8",
    )
    (pkg / "cli_only_organ" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "cli_only_organ" / "core.py").write_text(
        "def helper() -> int:\n    return 0\n",
        encoding="utf-8",
    )
    (root / "scripts" / "cli_helper.py").write_text(
        "from fractalpus.cli_only_organ import core\n"
        "\n"
        "def main() -> int:\n"
        "    return core.helper()\n",
        encoding="utf-8",
    )
    return root


# ---------------------------------------------------------------------------
# 1. cli_cells static AST reachability, live execution, receipts, and reload
# ---------------------------------------------------------------------------


def test_cli_cells_all_nine_targets_ast_reachable_and_consumed() -> None:
    init_path = REPO_ROOT / "fractalpus" / "commands" / "cli_cells" / "__init__.py"
    init_imports, init_refs = _collect_runtime_ast_imports_and_loads(init_path)

    for cell_name in CLI_CELL_NON_PRIVATE_TARGETS:
        assert cell_name in init_imports, f"{cell_name} not imported in cli_cells/__init__.py"
        assert cell_name in init_refs, f"{cell_name} imported but never consumed at runtime"

    checks_path = (
        REPO_ROOT / "fractalpus" / "commands" / "cli_cells" / "doctor_checks_cell.py"
    )
    checks_imports, checks_refs = _collect_runtime_ast_imports_and_loads(checks_path)
    assert "_check_topology_and_l3" in checks_imports
    assert "_run_doctor_extra_checks" in checks_imports
    assert "_check_topology_and_l3" in checks_refs
    assert "_run_doctor_extra_checks" in checks_refs

    # Sanity-check target modules exist on disk.
    for target in ALL_CLI_CELL_TARGETS:
        target_file = REPO_ROOT / "fractalpus" / "commands" / "cli_cells" / f"{target}.py"
        assert target_file.is_file(), f"Missing target file: {target_file}"


def test_register_all_cli_cells_emits_verified_decision_effect_receipts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="cmd")
    registered = cli_cells.register_all_cli_cells(subparsers)

    registered_stems = {name.rsplit(".", 1)[-1] for name in registered}
    for cell_name in CLI_CELL_NON_PRIVATE_TARGETS:
        assert cell_name in registered_stems, f"{cell_name} was not registered"

    ledger_path = ops_dir / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    events = read_ledger_events(ledger_path=ledger_path)
    effective_events = [e for e in events if e.get("event_type") == "effective"]
    assert effective_events

    by_organ: dict[str, dict[str, Any]] = {}
    for ev in effective_events:
        verdict = evaluate_decision_effect_gates(ev)
        assert verdict["effective_state"] == "EFFECTIVE", f"Failed gates for {ev.get('organ_id')}: {verdict}"
        assert verdict["operational_credit"] == 1.0
        assert verdict["downgraded"] is False
        assert verdict["self_certified_rejected"] is False
        assert all(verdict["gates"].values())
        by_organ[str(ev.get("organ_id"))] = verdict

    assert "fractalpus.commands.cli_cells" in by_organ
    for cell_name in CLI_CELL_NON_PRIVATE_TARGETS:
        assert f"fractalpus.commands.cli_cells.{cell_name}" in by_organ


def test_dispatch_cli_cells_passthrough_capabilities_verify_live_and_receipts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    out_fast = tmp_path / "caps_fast.json"
    out_live = tmp_path / "caps_live.json"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    rc = cli_cells.dispatch_cli_cells_passthrough(
        [
            "capabilities",
            "--repo",
            str(repo),
            "--json",
            "--out",
            str(out_fast),
        ]
    )
    assert isinstance(rc, int)
    assert out_fast.is_file()
    fast_payload = json.loads(out_fast.read_text(encoding="utf-8"))
    assert rc == 0, f"Expected capabilities exit 0, got {rc}; payload={fast_payload}"

    events = read_ledger_events(ledger_path=ops_dir / "capability_ledger.jsonl")
    caps_effective = [
        e
        for e in events
        if e.get("organ_id") == "fractalpus.commands.cli_cells.doctor_caps_cell"
        and e.get("event_type") == "effective"
    ]
    assert caps_effective, "Expected effective receipt for doctor_caps_cell passthrough"
    verdict = evaluate_decision_effect_gates(caps_effective[-1])
    assert verdict["effective_state"] in {"CONSUMED", "EFFECTIVE"}
    assert verdict["operational_credit"] == 1.0
    assert verdict["activation_mechanism"] == "cli_cells.dispatch_cli_cells_passthrough"

    # Also exercise --verify-live without failing on unrelated external Windows
    # hook.spool_filter probe timeouts in rc.
    rc_live = cli_cells.dispatch_cli_cells_passthrough(
        [
            "capabilities",
            "--repo",
            str(repo),
            "--verify-live",
            "--json",
            "--out",
            str(out_live),
        ]
    )
    assert isinstance(rc_live, int)
    assert out_live.is_file()
    payload = json.loads(out_live.read_text(encoding="utf-8"))

    assert "wiring_coverage" in payload
    assert payload["wiring_coverage"]["ok"] is True
    assert "octopus_ledger_mcp" in payload
    assert payload["octopus_ledger_mcp"]["ok"] is True
    assert "octopus_integration_backlog" in payload["octopus_ledger_mcp"]["tool_names"]
    assert "octopus_verify_decision_effects" in payload["octopus_ledger_mcp"]["tool_names"]
    assert payload["octopus_ledger_mcp"]["decision_effects"]["summary"]["verified_effective"] >= 1


def test_doctor_checks_cell_consumes_extra_checks_and_emits_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "repo"
    ops_dir = repo_dir / ".ops"
    plugins_dir = tmp_path / "plugins"
    ops_dir.mkdir(parents=True)
    plugins_dir.mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    report = doctor_checks_cell._run_doctor_checks(repo_dir, plugins_dir)
    assert isinstance(report, dict)
    assert "checks" in report
    check_names = {c.get("name") for c in report["checks"] if isinstance(c, dict)}
    # Checks produced specifically by _doctor_checks_extra.py helpers
    assert "topology_config" in check_names
    assert "l3_models" in check_names
    assert "repo_toolchains" in check_names
    assert "accelerators" in check_names

    events = read_ledger_events(ledger_path=ops_dir / "capability_ledger.jsonl")
    extra_events = [
        e
        for e in events
        if e.get("organ_id") == "fractalpus.commands.cli_cells._doctor_checks_extra"
        and e.get("event_type") == "effective"
    ]
    assert extra_events, "Expected effective receipt for _doctor_checks_extra"
    verdict = evaluate_decision_effect_gates(extra_events[-1])
    assert verdict["effective_state"] == "EFFECTIVE"
    assert verdict["operational_credit"] == 1.0
    assert verdict["consumer_id"] == "fractalpus.commands.cli_cells.doctor_checks_cell"


def test_cli_cell_cache_clear_and_reload_preserve_all_builtins() -> None:
    cli_cells.clear_cli_cell_cache()
    first = cli_cells.discover_cli_cells(reload=False)
    reloaded = cli_cells.discover_cli_cells(reload=True)

    first_names = [m.__name__.rsplit(".", 1)[-1] for m in first]
    reloaded_names = [m.__name__.rsplit(".", 1)[-1] for m in reloaded]
    assert first_names == reloaded_names
    for cell_name in CLI_CELL_NON_PRIVATE_TARGETS:
        assert cell_name in reloaded_names
    assert cli_cells.get_cli_cell_discovery_errors() == []


# ---------------------------------------------------------------------------
# 2. subpackage_wiring_coverage sync, rejection of fake receipts, and probe
# ---------------------------------------------------------------------------


def test_sync_wiring_coverage_resolves_verified_and_rejects_unverified_receipts(
    tmp_path: Path,
) -> None:
    repo = _create_synthetic_wiring_repo(tmp_path / "repo")
    ops_dir = repo / ".ops"

    # Valid 4-gate receipts (EFFECTIVE and CONSUMED)
    _emit_verified_effect(
        ops_dir,
        "fractalpus.wired_organ",
        consumer_id="fractalpus.cli",
        claimed_state="EFFECTIVE",
    )
    _emit_verified_effect(
        ops_dir,
        "fractalpus.consumed_organ",
        consumer_id="fractalpus.cli",
        claimed_state="CONSUMED",
    )

    # Invalid receipts that MUST NOT earn WIRED_ACTIVE / CONSUMED:
    # (a) Self-certified receipt for unwired_organ
    record_organ_activation(
        "fractalpus.unwired_organ",
        phase="runtime",
        invoked=True,
        effective=True,
        provenance="live_execution",
        ops_dir=ops_dir,
        decision_contract={
            "schema_version": "DecisionContractV1",
            "producer_id": "fractalpus.unwired_organ",
            "identified_consumer": "fractalpus.unwired_organ",
            "activation_mechanism": "runtime.self",
            "default_on": True,
            "provenance": "live_execution",
        },
        decision_effect={
            "schema_version": "DecisionEffectV1",
            "producer_id": "fractalpus.unwired_organ",
            "identified_consumer": "fractalpus.unwired_organ",
            "claimed_state": "EFFECTIVE",
            "self_certified": True,
            "provenance": "live_execution",
            "behavioral_delta": {
                "changed": True,
                "certified_by": "fractalpus.unwired_organ",
            },
        },
    )
    # (b) synthetic_test receipt for cli_only_organ
    _emit_verified_effect(
        ops_dir,
        "fractalpus.cli_only_organ",
        consumer_id="fractalpus.cli",
        claimed_state="EFFECTIVE",
        provenance="synthetic_test",
    )
    # (c) dry_run receipt for dry_run_organ
    _emit_verified_effect(
        ops_dir,
        "fractalpus.dry_run_organ",
        consumer_id="fractalpus.cli",
        claimed_state="CONSUMED",
        provenance="dry_run",
    )

    res = sync_wiring_coverage_to_integration_backlog(repo, ops_dir=ops_dir)
    assert res["verified_effects_count"] == 2
    assert "fractalpus.wired_organ" in res["wired_active_ids"]
    assert "fractalpus.consumed_organ" in res["consumed_ids"]
    assert "fractalpus.unwired_organ" not in res["wired_active_ids"]
    assert "fractalpus.cli_only_organ" not in res["wired_active_ids"]
    assert "fractalpus.dry_run_organ" not in res["wired_active_ids"]
    assert "unwired_organ" in res["open_gap_ids"]
    assert "cli_only_organ" in res["open_gap_ids"]

    backlog = load_integration_backlog(ops_dir)
    entries = backlog["entries"]
    assert entries["fractalpus.wired_organ"]["discovery_status"] == "WIRED_ACTIVE"
    assert entries["fractalpus.wired_organ"]["decision_effect_state"] == "EFFECTIVE"
    assert entries["fractalpus.wired_organ"]["status"] == "resolved"
    assert entries["fractalpus.wired_organ"]["compost_eligible"] is False

    assert entries["fractalpus.consumed_organ"]["discovery_status"] == "WIRED_ACTIVE"
    assert entries["fractalpus.consumed_organ"]["decision_effect_state"] == "CONSUMED"
    assert entries["fractalpus.consumed_organ"]["status"] == "resolved"

    assert entries["unwired_organ"]["status"] == "open"
    assert entries["unwired_organ"]["gap_type"] == "INTEGRATION_GAP"
    assert entries["unwired_organ"]["classification"] == "UNREALIZED_POTENTIAL"
    assert entries["unwired_organ"]["compost_eligible"] is False

    assert entries["cli_only_organ"]["status"] == "open"
    assert entries["cli_only_organ"]["gap_type"] == "INTEGRATION_GAP"
    assert entries["cli_only_organ"]["compost_eligible"] is False


def test_audit_subpackage_wiring_coverage_emits_four_gate_receipt(
    tmp_path: Path,
) -> None:
    repo = _create_synthetic_wiring_repo(tmp_path / "repo")
    spec = next(
        (r for r in get_organ_probe_registry() if r["id"] == "subpackage_wiring_coverage"),
        None,
    )
    assert spec is not None

    ctx = OrganProbeContext(
        spec=spec,
        repo_root=repo,
        package_root=repo,
        shipped_cfg={},
        active_cfg={},
        init_res={"ok": True, "detail": "ok"},
        has_prior_waves=True,
    )
    report = audit_subpackage_wiring_coverage(ctx)
    assert report["id"] == "subpackage_wiring_coverage"
    assert report["verdict"] in {"UNIT_ONLY_UNWIRED", "CLI_ONLY_SHELFWARE", "ACTIVE_LIVE"}

    events = read_ledger_events(ledger_path=repo / ".ops" / "capability_ledger.jsonl")
    probe_events = [
        e
        for e in events
        if e.get("organ_id") == "fractalpus.organ_probes.subpackage_wiring_coverage"
        and e.get("event_type") == "effective"
    ]
    assert probe_events, "Expected effective receipt from audit_subpackage_wiring_coverage"
    verdict = evaluate_decision_effect_gates(probe_events[-1])
    assert verdict["effective_state"] == "EFFECTIVE"
    assert verdict["operational_credit"] == 1.0
    assert verdict["provenance"] == "live_execution"
    assert verdict["consumer_id"] == "fractalpus.organ_activation_audit"
    assert all(verdict["gates"].values())


# ---------------------------------------------------------------------------
# 3. octopus_ledger_tools queries, security guards, registry purity, receipts
# ---------------------------------------------------------------------------


def test_octopus_ledger_tools_zero_import_time_registry_mutation() -> None:
    def _run(code: str) -> dict[str, Any]:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    data_default = _run(
        "import json\n"
        "from fractalpus.mcp_server.tools import _TOOL_REGISTRY\n"
        "before = sorted(_TOOL_REGISTRY.keys())\n"
        "import fractalpus.mcp_server.octopus_ledger_tools as olt\n"
        "after = sorted(_TOOL_REGISTRY.keys())\n"
        "registered = olt.register_octopus_ledger_tools()\n"
        "after_reg = sorted(_TOOL_REGISTRY.keys())\n"
        "print(json.dumps({'before': before, 'after': after, 'registered': registered, 'after_reg': after_reg}))\n"
    )
    assert data_default["before"] == data_default["after"]
    assert "octopus_integration_backlog" not in data_default["after"]
    assert "octopus_verify_decision_effects" not in data_default["after"]
    assert data_default["registered"] == ["octopus_ledger_report", "octopus_organ_census"]
    assert "octopus_integration_backlog" not in data_default["after_reg"]
    assert "octopus_verify_decision_effects" not in data_default["after_reg"]

    data_extended = _run(
        "import json\n"
        "from fractalpus.mcp_server.tools import _TOOL_REGISTRY\n"
        "import fractalpus.mcp_server.octopus_ledger_tools as olt\n"
        "registered = olt.register_octopus_ledger_tools(include_extended=True)\n"
        "after_reg = sorted(_TOOL_REGISTRY.keys())\n"
        "print(json.dumps({'registered': registered, 'after_reg': after_reg}))\n"
    )
    assert data_extended["registered"] == [
        "octopus_integration_backlog",
        "octopus_ledger_report",
        "octopus_organ_census",
        "octopus_verify_decision_effects",
    ]
    assert "octopus_integration_backlog" in data_extended["after_reg"]
    assert "octopus_verify_decision_effects" in data_extended["after_reg"]

    data_backlog = _run(
        "import json\n"
        "from fractalpus.mcp_server.tools import _TOOL_REGISTRY\n"
        "import fractalpus.mcp_server.octopus_ledger_tools as olt\n"
        "registered = olt.register_octopus_backlog_tools()\n"
        "after_reg = sorted(_TOOL_REGISTRY.keys())\n"
        "print(json.dumps({'registered': registered, 'after_reg': after_reg}))\n"
    )
    assert data_backlog["registered"] == [
        "octopus_integration_backlog",
        "octopus_verify_decision_effects",
    ]
    assert "octopus_integration_backlog" in data_backlog["after_reg"]
    assert "octopus_verify_decision_effects" in data_backlog["after_reg"]
    assert "octopus_ledger_report" not in data_backlog["after_reg"]
    assert "octopus_organ_census" not in data_backlog["after_reg"]


def test_call_octopus_integration_backlog_filters_and_emits_receipt(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)

    upsert_integration_backlog(
        ops_dir,
        [
            {
                "item_id": "alpha_organ",
                "organ_id": "alpha_organ",
                "gap_type": "INTEGRATION_GAP",
                "owner": "team_a",
                "status": "open",
            },
            {
                "item_id": "beta_organ",
                "organ_id": "beta_organ",
                "gap_type": "STAGED_DEPENDENCY",
                "owner": "team_b",
                "status": "open",
            },
        ],
        source="test_fixture",
    )

    res = octopus_ledger_tools.call_octopus_ledger_tool(
        "octopus_integration_backlog",
        {"status_filter": "open", "gap_type": "INTEGRATION_GAP", "owner": "team_a"},
        repo_root=repo,
    )
    assert res["summary"]["total"] == 2
    assert res["summary"]["open"] == 2
    assert len(res["entries"]) == 1
    assert res["entries"][0]["item_id"] == "alpha_organ"

    events = read_ledger_events(ledger_path=ops_dir / "capability_ledger.jsonl")
    tool_events = [
        e
        for e in events
        if e.get("organ_id") == "fractalpus.mcp_server.octopus_ledger_tools"
        and e.get("event_type") == "effective"
    ]
    assert tool_events
    verdict = evaluate_decision_effect_gates(tool_events[-1])
    assert verdict["effective_state"] == "EFFECTIVE"
    assert verdict["operational_credit"] == 1.0
    assert verdict["consumer_id"] == "fractalpus.mcp_server.tools"
    assert verdict["provenance"] == "live_execution"


def test_call_octopus_verify_decision_effects_and_filters(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)

    _emit_verified_effect(
        ops_dir,
        "fractalpus.eff_organ",
        consumer_id="fractalpus.cli",
        claimed_state="EFFECTIVE",
    )
    _emit_verified_effect(
        ops_dir,
        "fractalpus.cons_organ",
        consumer_id="fractalpus.cli",
        claimed_state="CONSUMED",
    )
    record_organ_activation(
        "fractalpus.bad_self_cert",
        phase="runtime",
        invoked=True,
        effective=True,
        provenance="live_execution",
        ops_dir=ops_dir,
        decision_contract={
            "schema_version": "DecisionContractV1",
            "producer_id": "fractalpus.bad_self_cert",
            "identified_consumer": "fractalpus.bad_self_cert",
            "activation_mechanism": "runtime.self",
            "default_on": True,
            "provenance": "live_execution",
        },
        decision_effect={
            "schema_version": "DecisionEffectV1",
            "producer_id": "fractalpus.bad_self_cert",
            "identified_consumer": "fractalpus.bad_self_cert",
            "claimed_state": "EFFECTIVE",
            "self_certified": True,
            "provenance": "live_execution",
        },
    )
    _emit_verified_effect(
        ops_dir,
        "fractalpus.synth_organ",
        consumer_id="fractalpus.cli",
        claimed_state="EFFECTIVE",
        provenance="synthetic_test",
    )

    res = octopus_ledger_tools.call_octopus_ledger_tool(
        "octopus_verify_decision_effects",
        {"only_verified": True},
        repo_root=repo,
    )
    assert res["summary"]["verified_effective"] == 1
    assert res["summary"]["verified_consumed"] == 1
    assert res["summary"]["self_certified_rejected"] >= 1
    assert res["verified_active_organs"] == [
        "fractalpus.cons_organ",
        "fractalpus.eff_organ",
    ]
    assert all(
        v["effective_state"] in {"CONSUMED", "EFFECTIVE"} for v in res["verdicts"]
    )

    by_organ = octopus_ledger_tools.call_octopus_ledger_tool(
        "octopus_verify_decision_effects",
        {"organ_id": "fractalpus.cons_organ"},
        repo_root=repo,
    )
    assert by_organ["verified_active_organs"] == ["fractalpus.cons_organ"]
    assert all(v["organ_id"] == "fractalpus.cons_organ" for v in by_organ["verdicts"])


def test_octopus_ledger_tools_reject_path_traversal_and_unknown_args(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True)

    for tool_name in ("octopus_integration_backlog", "octopus_verify_decision_effects"):
        with pytest.raises(MCPToolError):
            octopus_ledger_tools.call_octopus_ledger_tool(
                tool_name,
                {"ops_dir": "../outside"},
                repo_root=repo,
            )
        with pytest.raises(MCPToolError):
            octopus_ledger_tools.call_octopus_ledger_tool(
                tool_name,
                {"unexpected_arg": True},
                repo_root=repo,
            )


# ---------------------------------------------------------------------------
# 4. Negative behavioral tests (zero self-cert, zero false effective credit)
# ---------------------------------------------------------------------------


def test_register_all_cli_cells_skip_cmds_and_zero_cmd_emit_no_effective_credit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="cmd")
    cli_cells.register_all_cli_cells(subparsers, skip_cmds={"capabilities", "discover"})

    ledger_path = ops_dir / "capability_ledger.jsonl"
    events = read_ledger_events(ledger_path=ledger_path) if ledger_path.is_file() else []
    caps_events = [
        e
        for e in events
        if e.get("organ_id") == "fractalpus.commands.cli_cells.doctor_caps_cell"
    ]
    assert not any(e.get("event_type") == "effective" for e in caps_events)
    for ev in caps_events:
        verdict = evaluate_decision_effect_gates(ev)
        assert verdict["effective_state"] != "EFFECTIVE"
        assert verdict["operational_credit"] == 0.0

    # Zero-command cell must emit no effective receipt for either itself or cli_cells.
    ops_empty = tmp_path / "ops_empty"
    ops_empty.mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_empty))

    noop_mod = types.ModuleType("fractalpus.commands.cli_cells.noop_cell")

    def _noop_register_parser(_sp: Any) -> None:
        return None

    noop_mod.register_parser = _noop_register_parser  # type: ignore[attr-defined]
    monkeypatch.setattr(cli_cells, "discover_cli_cells", lambda reload=False, strict=False: [noop_mod])

    parser2 = argparse.ArgumentParser(prog="fractalpus")
    subparsers2 = parser2.add_subparsers(dest="cmd")
    cli_cells.register_all_cli_cells(subparsers2)

    empty_ledger = ops_empty / "capability_ledger.jsonl"
    empty_events = read_ledger_events(ledger_path=empty_ledger) if empty_ledger.is_file() else []
    assert not any(
        e.get("event_type") == "effective"
        and e.get("organ_id") in {noop_mod.__name__, "fractalpus.commands.cli_cells"}
        for e in empty_events
    )
    assert empty_events == []


def test_dispatch_cli_cells_passthrough_dry_run_and_help_earn_no_effective_credit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dry_mod = types.ModuleType("fractalpus.commands.cli_cells.fake_passthrough_cell")
    dry_mod.passthrough_dispatch = lambda _raw_argv: 0  # type: ignore[attr-defined]
    monkeypatch.setattr(cli_cells, "discover_cli_cells", lambda reload=False, strict=False: [dry_mod])

    ops_dry = tmp_path / ".ops"
    ops_dry.mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dry))

    rc_dry = cli_cells.dispatch_cli_cells_passthrough(["fake_cmd", "--dry-run"])
    assert rc_dry == 0
    dry_events = read_ledger_events(ledger_path=ops_dry / "capability_ledger.jsonl")
    cell_dry_events = [e for e in dry_events if e.get("organ_id") == dry_mod.__name__]
    assert cell_dry_events
    assert any(e.get("provenance") == "dry_run" for e in cell_dry_events)
    assert all(e.get("provenance") != "live_execution" for e in cell_dry_events)
    assert not any(e.get("event_type") == "effective" for e in cell_dry_events)
    for ev in cell_dry_events:
        verdict = evaluate_decision_effect_gates(ev)
        assert verdict["effective_state"] != "EFFECTIVE"
        assert verdict["operational_credit"] == 0.0

    ops_help = tmp_path / "ops_help"
    ops_help.mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_help))

    rc_help = cli_cells.dispatch_cli_cells_passthrough(["fake_cmd", "--help"])
    assert rc_help == 0
    help_ledger = ops_help / "capability_ledger.jsonl"
    help_events = read_ledger_events(ledger_path=help_ledger) if help_ledger.is_file() else []
    cell_help_events = [e for e in help_events if e.get("organ_id") == dry_mod.__name__]
    assert not any(e.get("event_type") == "effective" for e in cell_help_events)
    for ev in cell_help_events:
        verdict = evaluate_decision_effect_gates(ev)
        assert verdict["operational_credit"] == 0.0


def test_octopus_verify_decision_effects_missing_and_empty_ledger_no_self_cert(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    ledger_path = ops_dir / "capability_ledger.jsonl"

    res_missing = octopus_ledger_tools.call_octopus_ledger_tool(
        "octopus_verify_decision_effects",
        {},
        repo_root=repo,
    )
    assert res_missing["summary"]["evaluated"] == 0
    assert res_missing["verified_active_organs"] == []
    assert not ledger_path.exists()

    ledger_path.write_text("", encoding="utf-8")
    res_empty = octopus_ledger_tools.call_octopus_ledger_tool(
        "octopus_verify_decision_effects",
        {},
        repo_root=repo,
    )
    assert res_empty["summary"]["evaluated"] == 0
    assert res_empty["verified_active_organs"] == []
    assert read_ledger_events(ledger_path=ledger_path) == []


def test_audit_subpackage_wiring_coverage_no_ops_or_persist_false_skips_writes(
    tmp_path: Path,
) -> None:
    spec = next(
        (r for r in get_organ_probe_registry() if r["id"] == "subpackage_wiring_coverage"),
        None,
    )
    assert spec is not None

    # Case 1: repo without .ops/ directory must not create .ops/.
    repo_no_ops = _create_synthetic_wiring_repo(tmp_path / "repo_no_ops")
    shutil.rmtree(repo_no_ops / ".ops")
    ctx_no_ops = OrganProbeContext(
        spec=spec,
        repo_root=repo_no_ops,
        package_root=repo_no_ops,
        shipped_cfg={},
        active_cfg={},
        init_res={"ok": True, "detail": "ok"},
        has_prior_waves=True,
    )
    report_no_ops = audit_subpackage_wiring_coverage(ctx_no_ops)
    assert report_no_ops["id"] == "subpackage_wiring_coverage"
    assert not (repo_no_ops / ".ops").exists()

    # Case 2: persist_backlog=False must skip backlog and ledger writes.
    repo_no_persist = _create_synthetic_wiring_repo(tmp_path / "repo_no_persist")
    ctx_no_persist = types.SimpleNamespace(
        spec=spec,
        repo_root=repo_no_persist,
        package_root=repo_no_persist,
        shipped_cfg={},
        active_cfg={},
        init_res={"ok": True, "detail": "ok"},
        has_prior_waves=True,
        persist_backlog=False,
    )
    report_no_persist = audit_subpackage_wiring_coverage(ctx_no_persist)  # type: ignore[arg-type]
    assert report_no_persist["id"] == "subpackage_wiring_coverage"
    assert not (repo_no_persist / ".ops" / "integration_backlog.json").exists()
    assert not (repo_no_persist / ".ops" / "capability_ledger.jsonl").exists()


def test_sync_wiring_coverage_blocks_subsystem_resolution_until_all_deps_resolved(
    tmp_path: Path,
) -> None:
    repo = _create_synthetic_wiring_repo(tmp_path / "repo")
    ops_dir = repo / ".ops"

    _emit_verified_effect(
        ops_dir,
        "fractalpus.wired_organ",
        consumer_id="fractalpus.cli",
        claimed_state="EFFECTIVE",
    )
    # Direct receipt for the subsystem must NOT override an unresolved dependency.
    _emit_verified_effect(
        ops_dir,
        "subsystem:combo_subsystem",
        consumer_id="fractalpus.cli",
        claimed_state="EFFECTIVE",
    )
    upsert_integration_backlog(
        ops_dir,
        [
            {
                "item_id": "subsystem:combo_subsystem",
                "organ_id": "subsystem:combo_subsystem",
                "kind": "subsystem",
                "status": "open",
                "depends_on": ["fractalpus.wired_organ", "unwired_organ"],
            }
        ],
        source="test_fixture",
    )

    res_blocked = sync_wiring_coverage_to_integration_backlog(repo, ops_dir=ops_dir)
    entries_blocked = load_integration_backlog(ops_dir)["entries"]
    assert "subsystem:combo_subsystem" not in res_blocked["resolved_ids"]
    assert entries_blocked["subsystem:combo_subsystem"]["status"] == "open"
    assert entries_blocked["subsystem:combo_subsystem"].get("decision_effect_state") not in {
        "EFFECTIVE",
        "CONSUMED",
    }
    assert entries_blocked["fractalpus.wired_organ"]["status"] == "resolved"
    assert entries_blocked["unwired_organ"]["status"] == "open"

    _emit_verified_effect(
        ops_dir,
        "fractalpus.unwired_organ",
        consumer_id="fractalpus.cli",
        claimed_state="EFFECTIVE",
    )
    res_unblocked = sync_wiring_coverage_to_integration_backlog(repo, ops_dir=ops_dir)
    entries_unblocked = load_integration_backlog(ops_dir)["entries"]
    assert "subsystem:combo_subsystem" in res_unblocked["resolved_ids"]
    assert entries_unblocked["subsystem:combo_subsystem"]["status"] == "resolved"
    assert entries_unblocked["subsystem:combo_subsystem"]["decision_effect_state"] == "EFFECTIVE"
