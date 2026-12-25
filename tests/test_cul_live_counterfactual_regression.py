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

_HARNESS = regression._load_gauntlet()


def test_load_gauntlet_repointed_to_counterfactual_harness() -> None:
    assert _HARNESS.__name__ == "fractalpus.cul.counterfactual_harness"


def test_run_regression_default_unit_verified_passes() -> None:
    receipt = regression.run_regression()
    assert receipt.ok is True
    assert receipt.aborted is False
    assert receipt.schema_version == regression.SCHEMA_VERSION
    assert receipt.verification_level == "unit_verified"
    assert receipt.gauntlet_ok is True
    assert receipt.false_positives == 0
    assert receipt.false_negatives == 0
    assert receipt.gauntlet_receipt["verification_level"] == "fixture_only"
    assert all(receipt.sla_verdicts.values())
    assert len(receipt.probes) >= 1
    assert all(probe["available"] is False for probe in receipt.probes)
    assert len(receipt.safety_checks) >= 1
    assert all(check["passed"] is True for check in receipt.safety_checks)


def test_probes_graceful_fallback_on_unreachable_endpoints() -> None:
    unreachable = "http://127.0.0.1:1/health"
    receipt = regression.run_regression(
        rust_capture_endpoint=unreachable,
        daemon_url=unreachable,
        allowed_origins=("http://127.0.0.1:1",),
    )
    assert receipt.aborted is False
    assert receipt.verification_level == "unit_verified"
    assert len(receipt.probes) >= 1
    for probe in receipt.probes:
        assert probe["available"] is False
        assert probe["verification_level"] == "unit_verified"
        assert probe["detail"].startswith("probe_error:")


def test_sla_thresholds_enforced() -> None:
    tight_receipt = regression.run_regression(
        sla=regression.RegressionSLA(max_latency_ms=0.0001)
    )
    assert tight_receipt.sla_verdicts["latency_ok"] is False
    assert tight_receipt.ok is False

    def inverted_evaluator(variant: object) -> object:
        predicted = "defect" if variant.expected == "pass" else "pass"
        return _HARNESS.VariantOutcome(
            id=variant.id,
            expected=variant.expected,
            predicted=predicted,
            passed=False,
            duration_s=0.001,
            focus_theft_events=0,
            error=None,
            defect_count=1 if predicted == "defect" else 0,
            categories=["inverted_test"] if predicted == "defect" else [],
        )

    failing_receipt = regression.run_regression(
        sla=regression.RegressionSLA(max_false_positives=0, max_false_negatives=0),
        evaluator=inverted_evaluator,
    )
    assert failing_receipt.false_positives == 2
    assert failing_receipt.false_negatives == 8
    assert failing_receipt.sla_verdicts["false_positives_ok"] is False
    assert failing_receipt.sla_verdicts["false_negatives_ok"] is False
    assert failing_receipt.ok is False
    assert failing_receipt.aborted is False


def test_origin_restriction_enforced_nc_p4_03(monkeypatch: object) -> None:
    allowed = ("http://127.0.0.1:8080", "http://localhost:3000")
    assert regression.is_origin_allowed(allowed, "http://127.0.0.1:8080/health") is True
    assert regression.is_origin_allowed(allowed, "https://evil.example/blocked") is False

    check = regression.check_origin_restriction(allowed, "http://127.0.0.1:8080/health")
    assert check.name == "origin_allowlist_enforced"
    assert check.passed is True

    bad_check = regression.check_origin_restriction(allowed, "https://evil.example/blocked")
    assert bad_check.passed is False

    http_calls: list[str] = []
    harness_calls = 0

    def fail_probe(url: str, timeout: float = 0.5) -> object:
        http_calls.append(url)
        raise AssertionError("HTTP probe must not run when origin is disallowed")

    def fail_harness(**kwargs: object) -> object:
        nonlocal harness_calls
        harness_calls += 1
        raise AssertionError("Harness must not run when origin is disallowed")

    monkeypatch.setattr(regression.urllib.request, "urlopen", fail_probe)
    monkeypatch.setattr(_HARNESS, "run_counterfactual_harness", fail_harness)

    evil_receipt = regression.run_regression(daemon_url="https://evil.example/blocked")
    assert evil_receipt.ok is False
    assert evil_receipt.aborted is True
    assert evil_receipt.gauntlet_ok is False
    assert evil_receipt.gauntlet_receipt == {"aborted": True, "reason": "origin_not_allowed"}
    assert http_calls == []
    assert harness_calls == 0

    port_receipt = regression.run_regression(
        rust_capture_endpoint="http://127.0.0.1:8787/health",
        daemon_url="http://127.0.0.1:8788/health",
        allowed_origins=allowed,
    )
    assert port_receipt.ok is False
    assert port_receipt.aborted is True
    assert port_receipt.gauntlet_ok is False
    assert port_receipt.gauntlet_receipt["aborted"] is True
    assert port_receipt.gauntlet_receipt["reason"] == "origin_not_allowed"
    assert http_calls == []
    assert harness_calls == 0

    empty_receipt = regression.run_regression(allowed_origins=())
    assert empty_receipt.ok is False
    assert empty_receipt.aborted is True
    assert empty_receipt.gauntlet_receipt["reason"] == "origin_not_allowed"
    assert harness_calls == 0


def test_kill_switch_halts_run_nc_p4_02(monkeypatch: object) -> None:
    http_calls: list[str] = []
    harness_calls = 0

    def fail_probe(url: str, timeout: float = 0.5) -> object:
        http_calls.append(url)
        raise AssertionError("HTTP probe must not run when kill switch is engaged")

    def fail_harness(**kwargs: object) -> object:
        nonlocal harness_calls
        harness_calls += 1
        raise AssertionError("Harness must not run when kill switch is engaged")

    monkeypatch.setattr(regression.urllib.request, "urlopen", fail_probe)
    monkeypatch.setattr(_HARNESS, "run_counterfactual_harness", fail_harness)

    receipt = regression.run_regression(
        kill_switch_active=True,
        rust_capture_endpoint="http://127.0.0.1/health",
        daemon_url="http://localhost/health",
    )
    assert receipt.ok is False
    assert receipt.aborted is True
    assert receipt.gauntlet_ok is False
    assert receipt.gauntlet_receipt == {"aborted": True, "reason": "kill_switch_engaged"}
    assert http_calls == []
    assert harness_calls == 0
    assert all(p["detail"] == "skipped_kill_switch_engaged" for p in receipt.probes)

    by_name = {check["name"]: check for check in receipt.safety_checks}
    assert by_name["kill_switch_enforced"]["passed"] is False


def test_no_false_live_verified_without_harness_live_evidence(monkeypatch: object) -> None:
    class _FakeResp:
        status = 200

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

    class _FakeHarnessReceipt:
        ok = True
        aborted = False
        false_positives = 0
        false_negatives = 0
        parallel_ms = 1.0
        verification_level = "unit_verified"

        def to_dict(self) -> dict[str, object]:
            return {"ok": True, "verification_level": "unit_verified"}

    monkeypatch.setattr(regression.urllib.request, "urlopen", lambda url, timeout=0.5: _FakeResp())
    monkeypatch.setattr(_HARNESS, "run_counterfactual_harness", lambda **kwargs: _FakeHarnessReceipt())

    receipt = regression.run_regression(
        use_browser=True,
        rust_capture_endpoint="http://127.0.0.1/health",
        daemon_url="http://localhost/health",
    )
    assert receipt.ok is True
    assert receipt.aborted is False
    assert receipt.verification_level == "unit_verified"


def test_cli_default_json_and_output_file(tmp_path: Path) -> None:
    out_file = tmp_path / "live_counterfactual_regression.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT_PATH),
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
    assert data["aborted"] is False
    assert data["verification_level"] == "unit_verified"
    assert out_file.exists()
    assert json.loads(out_file.read_text(encoding="utf-8")) == data


def test_cli_simulate_kill_switch_aborts_nc_p4_02() -> None:
    proc = subprocess.run(
        [sys.executable, str(_SCRIPT_PATH), "--simulate-kill-switch", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    assert data["aborted"] is True
    assert data["gauntlet_receipt"] == {"aborted": True, "reason": "kill_switch_engaged"}


def test_cli_disallowed_daemon_url_aborts_nc_p4_03() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT_PATH),
            "--daemon-url",
            "https://evil.example/blocked",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    assert data["aborted"] is True
    assert data["gauntlet_receipt"] == {"aborted": True, "reason": "origin_not_allowed"}


def test_cli_dead_self_test_flag_rejected() -> None:
    proc = subprocess.run(
        [sys.executable, str(_SCRIPT_PATH), "--self-test"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2


def test_default_allowed_origins_loopback_ports_and_rejections() -> None:
    assert (
        regression.is_origin_allowed(regression.DEFAULT_ALLOWED_ORIGINS, "http://127.0.0.1:8080")
        is True
    )
    assert (
        regression.is_origin_allowed(
            regression.DEFAULT_ALLOWED_ORIGINS, "http://127.0.0.1:8080/health"
        )
        is True
    )
    assert (
        regression.is_origin_allowed(regression.DEFAULT_ALLOWED_ORIGINS, "http://localhost:3000")
        is True
    )
    assert (
        regression.is_origin_allowed(
            regression.DEFAULT_ALLOWED_ORIGINS, "http://localhost:3000/status"
        )
        is True
    )
    assert (
        regression.is_origin_allowed(
            regression.DEFAULT_ALLOWED_ORIGINS, "http://evil.example:8080"
        )
        is False
    )
    assert (
        regression.is_origin_allowed(
            regression.DEFAULT_ALLOWED_ORIGINS, "http://127.0.0.1.evil.example"
        )
        is False
    )
    assert (
        regression.is_origin_allowed(
            regression.DEFAULT_ALLOWED_ORIGINS, "http://127.0.0.1@evil.example"
        )
        is False
    )
    assert (
        regression.is_origin_allowed(
            regression.DEFAULT_ALLOWED_ORIGINS, "http://user:pass@127.0.0.1:8080"
        )
        is False
    )
    assert (
        regression.is_origin_allowed(
            regression.DEFAULT_ALLOWED_ORIGINS, "https://evil.example/blocked"
        )
        is False
    )


def test_deterministic_runner_sets_focus_theft_events_none() -> None:
    receipt = regression.run_regression()
    assert receipt.gauntlet_receipt["owned_pid_focus_theft_events"] is None
    for variant in receipt.gauntlet_receipt["variants"]:
        assert variant["focus_theft_events"] is None


def test_require_live_fails_closed_when_unavailable() -> None:
    receipt = regression.run_regression(require_live=True)
    assert receipt.ok is False
    assert receipt.verification_level != "live_verified"
    assert receipt.reason == "live_verification_required_unavailable"

    proc = subprocess.run(
        [sys.executable, str(_SCRIPT_PATH), "--require-live", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    assert data["reason"] == "live_verification_required_unavailable"
