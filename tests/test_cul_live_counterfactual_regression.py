"""Tests for scripts/cul_live_counterfactual_regression.py (#1370, Epic #1093)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "scripts" / "cul_live_counterfactual_regression.py"
)
_SPEC = importlib.util.spec_from_file_location("cul_live_counterfactual_regression", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
regression = importlib.util.module_from_spec(_SPEC)
sys.modules["cul_live_counterfactual_regression"] = regression
_SPEC.loader.exec_module(regression)

_GAUNTLET = regression._load_gauntlet()


def test_run_regression_default_unit_verified_passes() -> None:
    receipt = regression.run_regression()
    assert receipt.ok is True
    assert receipt.schema_version == regression.SCHEMA_VERSION
    assert receipt.verification_level == "unit_verified"
    assert receipt.gauntlet_ok is True
    assert receipt.false_positives == 0
    assert receipt.false_negatives == 0
    assert all(receipt.sla_verdicts.values())
    assert len(receipt.probes) == 2
    assert all(probe["available"] is False for probe in receipt.probes)
    assert len(receipt.safety_checks) == 2
    assert all(check["passed"] is True for check in receipt.safety_checks)


def test_probes_graceful_fallback_on_unreachable_endpoints() -> None:
    unreachable = "http://127.0.0.1:1/health"
    receipt = regression.run_regression(
        rust_capture_endpoint=unreachable,
        daemon_url=unreachable,
    )
    assert receipt.verification_level == "unit_verified"
    assert len(receipt.probes) == 2
    for probe in receipt.probes:
        assert probe["available"] is False
        assert probe["verification_level"] == "unit_verified"
        assert probe["detail"].startswith("probe_error:")


def test_sla_thresholds_enforced() -> None:
    tight_receipt = regression.run_regression(
        sla=regression.RegressionSLA(max_latency_ms=0.001)
    )
    assert tight_receipt.sla_verdicts["latency_ok"] is False
    assert tight_receipt.ok is False

    def inverted_evaluator(variant: object) -> object:
        predicted = "FAIL" if variant.expected == "PASS" else "PASS"
        return _GAUNTLET.VariantResult(
            id=variant.id,
            expected=variant.expected,
            predicted=predicted,
            correct=False,
            reason="inverted_test",
            duration_ms=1.0,
            foreground_interference=0,
        )

    failing_receipt = regression.run_regression(
        sla=regression.RegressionSLA(max_false_positives=0, max_false_negatives=0),
        evaluator=inverted_evaluator,
    )
    assert failing_receipt.false_positives == 1
    assert failing_receipt.false_negatives == 5
    assert failing_receipt.sla_verdicts["false_positives_ok"] is False
    assert failing_receipt.sla_verdicts["false_negatives_ok"] is False
    assert failing_receipt.ok is False


def test_origin_restriction_enforced() -> None:
    allowed = ("http://127.0.0.1:8080", "http://localhost:3000")
    assert regression.is_origin_allowed(allowed, "http://127.0.0.1:8080/health") is True
    assert regression.is_origin_allowed(allowed, "https://evil.example/x") is False

    check = regression.check_origin_restriction(allowed, "http://127.0.0.1:8080/health")
    assert check.name == "origin_allowlist_enforced"
    assert check.passed is True


def test_kill_switch_halts_run() -> None:
    receipt = regression.run_regression(kill_switch_active=True)
    assert receipt.ok is False
    assert receipt.gauntlet_ok is False
    assert receipt.gauntlet_receipt["aborted"] is True

    by_name = {check["name"]: check for check in receipt.safety_checks}
    assert by_name["kill_switch_enforced"]["passed"] is False


def test_cli_self_test_json_and_output_file(tmp_path: Path) -> None:
    out_file = tmp_path / "live_counterfactual_regression.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT_PATH),
            "--self-test",
            "--json",
            "--output",
            str(out_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["schema_version"] == regression.SCHEMA_VERSION
    assert data["ok"] is True
    assert data["verification_level"] == "unit_verified"
    assert out_file.exists()
    assert json.loads(out_file.read_text(encoding="utf-8")) == data
