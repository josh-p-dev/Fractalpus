"""Behavioral tests verifying live CLI/runtime wiring of previously unwired organs (#4479)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from fractalpus.commands.cli_cells.install_status_cell import _collect_status, cmd_status
from fractalpus.commands.cli_cells.jev_ci_peer_cell import cmd_route
from fractalpus.public_api import API_VERSION, FractalpusOrg
from fractalpus.routing.canonical_router import build_default_router


def test_cmd_route_recommend_wires_canonical_router_json(capsys) -> None:
    rc = cmd_route(argparse.Namespace(route_command="recommend", json=True))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)

    # Legacy keys preserved
    assert payload["ok"] is True
    assert payload["subcommand"] == "recommend"
    for key in ("economy", "filter_fn", "feature_fn", "topology_fn"):
        assert isinstance(payload[key], str) and payload[key]

    # Real CanonicalRouter -> SubscriptionArbitrageRouter -> arbitrage_cells output
    cr = payload["canonical_route"]
    assert cr["selected_substrate"] in cr["fallback_chain"]
    assert cr["s0_capacity_count"] >= 1
    assert "S0" in cr["layers_engaged"]
    assert "S2" in cr["layers_engaged"]
    assert isinstance(cr["s2_gear"], str) and cr["s2_gear"]
    assert cr["pricing_tier"]
    assert cr["intelligence_source"]
    assert cr["daily_budget_usd"] is None
    assert isinstance(cr["estimated_marginal_usd"], (int, float))
    assert cr["estimated_marginal_usd"] >= 0.0


def test_cmd_route_recommend_human_output(capsys) -> None:
    rc = cmd_route(argparse.Namespace(route_command="recommend", json=False))
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("route recommend ok=True ")
    assert "selected=" in out
    assert "s0_capacities=" in out
    assert "gear=" in out


def test_cmd_route_ledger_and_budget_unchanged(capsys) -> None:
    for subcmd in ("ledger", "budget"):
        rc = cmd_route(argparse.Namespace(route_command=subcmd, json=True))
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True
        assert payload["subcommand"] == subcmd
        assert payload["ledger"] == "BudgetLedger"


def test_cmd_route_risk_scores_diff_escalation(capsys) -> None:
    rc_low = cmd_route(
        argparse.Namespace(
            route_command="risk",
            files=["docs/notes.md"],
            diff_text=None,
            json=True,
        )
    )
    assert rc_low == 0
    low = json.loads(capsys.readouterr().out)
    assert low["ok"] is True
    assert low["subcommand"] == "risk"
    assert low["escalate"] is False
    assert low["escalation_target"] is None

    rc_crit = cmd_route(
        argparse.Namespace(
            route_command="risk",
            files=["hooks/guard.py"],
            diff_text=None,
            json=True,
        )
    )
    assert rc_crit == 0
    crit = json.loads(capsys.readouterr().out)
    assert crit["escalate"] is True
    assert crit["escalation_target"] == "peer_sniper"
    assert "critical:hooks" in crit["matched_rules"]

    # Human output path
    rc_txt = cmd_route(
        argparse.Namespace(
            route_command="risk",
            files=["hooks/guard.py"],
            diff_text=None,
            json=False,
        )
    )
    assert rc_txt == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("route risk ok=True ")
    assert "escalate=True" in out


def test_collect_status_and_cmd_status_wire_public_api(tmp_path: Path, capsys) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"schema_version": "2.0"}),
        encoding="utf-8",
    )
    (ops_dir / "MISSION.json").write_text(
        json.dumps({"status": "active"}),
        encoding="utf-8",
    )
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    info = _collect_status(repo_dir=tmp_path, plugins_dir=plugins_dir)
    pub = info["public_api"]
    assert pub["api_version"] == API_VERSION
    assert pub["initialized"] is True
    assert pub["schema_version"] == "2.0"
    assert pub["mission_status"] == "active"
    assert pub["files_present"]["fractalpus_json"] is True
    assert pub["files_present"]["mission_json"] is True
    assert pub["files_present"]["current_md"] is False

    rc = cmd_status(
        argparse.Namespace(repo=str(tmp_path), plugins_dir=str(plugins_dir), json=True)
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["public_api"]["initialized"] is True
    assert payload["public_api"]["api_version"] == API_VERSION


def test_collect_status_uninitialized_repo_via_public_api(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    info = _collect_status(repo_dir=tmp_path, plugins_dir=plugins_dir)
    assert info["public_api"]["initialized"] is False
    assert info["public_api"]["schema_version"] == "unknown"
    assert info["public_api"]["mission_status"] is None


def test_public_api_migrate_uses_migrations_proxy(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"schema_version": "1.0"}),
        encoding="utf-8",
    )
    sys.modules.pop("fractalpus.migrations", None)
    report = FractalpusOrg(tmp_path).migrate(target_schema="2.0", dry_run=True)
    assert "fractalpus.migrations" in sys.modules
    assert report.dry_run is True
    assert report.from_schema == "1.0"
    assert report.to_schema == "2.0"


def test_canonical_router_apply_intervention_credit_bridge() -> None:
    router = build_default_router()
    result = router.apply_intervention_credit(records=[])
    assert result["records_processed"] == 0
    assert result["bandit_adjustments"] == 0


def test_cli_cells_sterile_import_no_warning_no_smartscript_depot() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    code = (
        "import sys, warnings\n"
        "warnings.simplefilter('error', RuntimeWarning)\n"
        "import fractalpus.commands.cli_cells.jev_ci_peer_cell\n"
        "import fractalpus.commands.cli_cells.install_status_cell\n"
        "assert not any('smartscript_depot' in m for m in sys.modules), "
        "'smartscript_depot must not be imported'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
