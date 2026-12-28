"""Tests for cellular CLI command ``fractalpus frontier-conformal-voi``."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands, dispatch_passthrough, get_command_spec


def _peer_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def _read_ledger_entries(ops_dir: Path) -> list[dict]:
    ledger_path = ops_dir / "capability_ledger.jsonl"
    if not ledger_path.is_file():
        return []
    entries = []
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if text:
            entries.append(json.loads(text))
    return entries


# ---------------------------------------------------------------------------
# Always-run tests (ZERO dependency on unmerged peer branches)
# ---------------------------------------------------------------------------


def test_cellular_cli_discovery_and_spec() -> None:
    registry = discover_commands(reload=False)
    assert "frontier-conformal-voi" in registry
    spec = get_command_spec("frontier-conformal-voi")
    assert spec is not None
    assert spec.name == "frontier-conformal-voi"
    assert spec.passthrough is True
    assert spec.group == "epistemic"
    assert spec.dispatch is not None


def test_help_and_unknown_subcommand(capsys: pytest.CaptureFixture[str]) -> None:
    rc_help = dispatch_passthrough("frontier-conformal-voi", ["--help"])
    assert rc_help == 0
    out = capsys.readouterr().out
    assert "calibrate-online" in out
    assert "evalue-check" in out
    assert "design-experiment" in out
    assert "verify" in out
    assert "status" in out

    rc_empty = dispatch_passthrough("frontier-conformal-voi", [])
    assert rc_empty == 0
    capsys.readouterr()

    rc_unknown = dispatch_passthrough("frontier-conformal-voi", ["does-not-exist"])
    assert rc_unknown == 2
    err = capsys.readouterr().err
    assert "Unknown frontier-conformal-voi subcommand" in err


def test_status_json_and_human(capsys: pytest.CaptureFixture[str]) -> None:
    rc_json = dispatch_passthrough("frontier-conformal-voi", ["status", "--json"])
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "frontier-conformal-voi"
    assert payload["cli_registered"] is True
    assert "online_conformal_crc" in payload["modules"]
    assert "active_experiment_designer" in payload["modules"]
    assert "weighted_verifier_vote" in payload["consumer_hooks"]
    assert "VoIScoutAllocator" in payload["consumer_hooks"]

    rc_human = dispatch_passthrough("frontier-conformal-voi", ["status"])
    assert rc_human == 0
    out = capsys.readouterr().out
    assert "cli_registered=True" in out


@pytest.mark.parametrize(
    "argv",
    [
        # Missing losses / input-json
        ["calibrate-online"],
        # Out-of-range alpha / delta / gamma / prob
        ["calibrate-online", "--losses", "0.1,0.2", "--alpha", "0.0"],
        ["calibrate-online", "--losses", "0.1,0.2", "--alpha", "1.0"],
        ["calibrate-online", "--losses", "0.1,0.2", "--delta", "nan"],
        ["calibrate-online", "--losses", "0.1,0.2", "--gamma", "1.5"],
        ["calibrate-online", "--losses", "0.1,0.2", "--prob", "1.2"],
        # Out-of-range loss / propensity / mismatch
        ["calibrate-online", "--losses", "0.1,1.5"],
        ["calibrate-online", "--losses", "-0.1,0.2"],
        ["calibrate-online", "--losses", "0.1,0.2", "--propensities", "0.0,1.0"],
        ["calibrate-online", "--losses", "0.1,0.2", "--propensities", "0.5"],
        ["calibrate-online", "--losses", "0.1,nan"],
        ["calibrate-online", "--losses", "0.1,inf"],
        # Missing file
        ["calibrate-online", "--input-json", "nonexistent_file_99999.json"],
        # evalue-check invalid inputs
        ["evalue-check"],
        ["evalue-check", "--losses", "0.1,0.2", "--lambda-max", "0.0"],
        ["evalue-check", "--losses", "0.1,0.2", "--lambda-max", "1.1"],
        ["evalue-check", "--losses", "0.1,0.2", "--alpha", "-0.1"],
        ["evalue-check", "--losses", "0.1,0.2", "--propensities", "0.5,0.5,0.5"],
        # design-experiment invalid inputs
        ["design-experiment"],
        ["design-experiment", "--risk-prob", "0.0"],
        ["design-experiment", "--risk-prob", "1.0"],
        ["design-experiment", "--risk-prob", "nan"],
        ["design-experiment", "--risk-prob", "0.3", "--criticality", "0.0"],
        ["design-experiment", "--risk-prob", "0.3", "--irreversibility", "-1.0"],
        ["design-experiment", "--risk-prob", "0.3", "--failure-loss", "0.0"],
        ["design-experiment", "--risk-prob", "0.3", "--probes-json", "missing_probes_99999.json"],
        # verify invalid trials
        ["verify", "--trials", "199"],
        ["verify", "--trials", "0"],
    ],
)
def test_invalid_inputs_exit_code_2(argv: list[str]) -> None:
    rc = dispatch_passthrough("frontier-conformal-voi", argv)
    assert rc == 2


def test_malformed_json_input_exit_code_2(tmp_path: Path) -> None:
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{not valid json", encoding="utf-8")
    assert dispatch_passthrough("frontier-conformal-voi", ["calibrate-online", "--input-json", str(bad_file)]) == 2
    assert dispatch_passthrough("frontier-conformal-voi", ["evalue-check", "--input-json", str(bad_file)]) == 2
    assert (
        dispatch_passthrough(
            "frontier-conformal-voi",
            ["design-experiment", "--risk-prob", "0.3", "--probes-json", str(bad_file)],
        )
        == 2
    )


# ---------------------------------------------------------------------------
# Live end-to-end integration tests (skipped only when peer modules absent)
# ---------------------------------------------------------------------------


def test_calibrate_online_benign_and_shift(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("fractalpus.epistemic_calibration.online_conformal_crc")
    ops_dir = tmp_path / ".ops"

    rc_benign = dispatch_passthrough(
        "frontier-conformal-voi",
        [
            "calibrate-online",
            "--domain",
            "routing",
            "--losses",
            "0.01,0.02,0.03,0.02,0.01,0.02,0.01,0.02",
            "--prob",
            "0.8",
            "--ops-dir",
            str(ops_dir),
            "--json",
        ],
    )
    assert rc_benign == 0
    benign_payload = json.loads(capsys.readouterr().out)
    assert benign_payload["alarm_triggered"] is False
    assert benign_payload["step_count"] == 8

    entries = _read_ledger_entries(ops_dir)
    assert entries, "Expected capability ledger entry for calibrate-online"
    assert any(e.get("organ_id") == "frontier_conformal_voi" for e in entries)

    shift_losses = ",".join(["0.01"] * 10 + ["0.95"] * 35)
    rc_shift = dispatch_passthrough(
        "frontier-conformal-voi",
        [
            "calibrate-online",
            "--domain",
            "routing_shift",
            "--losses",
            shift_losses,
            "--json",
        ],
    )
    assert rc_shift == 1
    shift_payload = json.loads(capsys.readouterr().out)
    assert shift_payload["alarm_triggered"] is True


def test_evalue_check_benign_and_shift(capsys: pytest.CaptureFixture[str]) -> None:
    pytest.importorskip("fractalpus.epistemic_calibration.online_conformal_crc")

    rc_benign = dispatch_passthrough(
        "frontier-conformal-voi",
        ["evalue-check", "--losses", "0.02,0.03,0.01,0.04,0.02", "--json"],
    )
    assert rc_benign == 0
    benign = json.loads(capsys.readouterr().out)
    assert benign["alarm_triggered"] is False
    assert benign["step_count"] == 5

    shift_losses = ",".join(["0.95"] * 40)
    rc_shift = dispatch_passthrough(
        "frontier-conformal-voi",
        ["evalue-check", "--losses", shift_losses, "--json"],
    )
    assert rc_shift == 1
    shift = json.loads(capsys.readouterr().out)
    assert shift["alarm_triggered"] is True
    assert shift["log_wealth"] >= shift["threshold_log_wealth"]


def test_design_experiment_preview_and_simulate(
    capsys: pytest.CaptureFixture[str],
) -> None:
    pytest.importorskip("fractalpus.voi_planner.active_experiment_designer")

    rc_preview = dispatch_passthrough(
        "frontier-conformal-voi",
        ["design-experiment", "--risk-prob", "0.35", "--json"],
    )
    assert rc_preview == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["mode"] == "preview"
    assert preview["plan"] is not None

    rc_sim = dispatch_passthrough(
        "frontier-conformal-voi",
        ["design-experiment", "--risk-prob", "0.35", "--simulate", "--seed", "7", "--json"],
    )
    assert rc_sim == 0
    sim = json.loads(capsys.readouterr().out)
    assert sim["mode"] == "simulate"
    assert isinstance(sim["latent_is_defect"], bool)
    assert sim["plan"] is not None


def test_verify_crucible_and_ledger_envelope(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("fractalpus.epistemic_calibration.online_conformal_crc")
    pytest.importorskip("fractalpus.voi_planner.active_experiment_designer")
    ops_dir = tmp_path / ".ops"

    rc = dispatch_passthrough(
        "frontier-conformal-voi",
        ["verify", "--json", "--fail-on-violation", "--ops-dir", str(ops_dir)],
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["all_passed"] is True
    assert payload["passed_count"] == 4
    check_names = {c["name"] for c in payload["checks"]}
    assert check_names == {
        "f_t_minus_1_no_lookahead",
        "ville_type1_bound",
        "abrupt_shift_adaptation",
        "holdout_voi_dominance",
    }

    entries = _read_ledger_entries(ops_dir)
    assert entries, "Expected ledger entry from verify"
    matched = [e for e in entries if e.get("organ_id") == "frontier_conformal_voi"]
    assert matched
    details = [e.get("detail") or {} for e in matched]
    assert any(
        (d.get("decision_contract") or {}).get("schema_version") == "DecisionContractV1"
        and (d.get("decision_effect") or {}).get("schema_version") == "DecisionEffectV1"
        for d in details
    )
