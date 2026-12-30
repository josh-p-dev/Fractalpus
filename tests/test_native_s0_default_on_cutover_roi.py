"""Zero-mock tests for default-ON Pure-Blood S0 cutover and live fractalpus cost ROI."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from fractalpus.commands.cost_cmd import cmd_cost
from fractalpus.native_cutover.dispatcher import NativeHotPathDispatcher
from fractalpus.native_cutover.ledger import (
    record_native_invocation,
    summarize_native_ledger,
)
from fractalpus.native_cutover.policy import (
    NATIVE_DISABLE_ENV,
    NATIVE_FIRST_ENV,
    is_native_first_enabled,
    is_native_target_default_on,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_config_declares_default_on_native_cutover() -> None:
    cfg = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    cutover = cfg["native_cutover"]
    assert cutover["enabled"] is True
    assert cutover["default_on"] is True
    assert cutover["fail_closed_fallback"] is True
    assert cutover["targets"] == {"bus": True, "autopilot": True, "hooks": True}


def test_policy_defaults_on_and_respects_explicit_opt_out() -> None:
    assert is_native_first_enabled(env={}) is True
    assert is_native_target_default_on("bus", env={}) is True
    assert is_native_target_default_on("autopilot", env={}) is True
    assert is_native_target_default_on("hooks", env={}) is True
    assert is_native_target_default_on("bus_comms", env={}) is True

    assert is_native_first_enabled(env={NATIVE_DISABLE_ENV: "1"}) is False
    assert is_native_target_default_on("bus", env={NATIVE_DISABLE_ENV: "1"}) is False

    for val in ("0", "false", "no", "off", "FALSE"):
        assert is_native_first_enabled(env={NATIVE_FIRST_ENV: val}) is False
        assert is_native_target_default_on("hooks", env={NATIVE_FIRST_ENV: val}) is False


def test_ledger_records_honest_native_and_python_fallback_receipts(tmp_path: Path) -> None:
    native_res = record_native_invocation(
        tmp_path,
        target="bus_comms",
        used_native=True,
        elapsed_ms=5.0,
        python_baseline_ms=85.0,
        binary_sha256="a" * 64,
    )
    assert native_res["execution_mode"] == "native"
    assert native_res["fallback_used"] is False
    assert native_res["fallback_reason"] == ""

    fallback_res = record_native_invocation(
        tmp_path,
        target="hooks",
        used_native=False,
        elapsed_ms=12.5,
        python_baseline_ms=60.0,
        fallback_reason="binary_missing",
    )
    assert fallback_res["execution_mode"] == "python_fallback"
    assert fallback_res["fallback_used"] is True
    assert fallback_res["fallback_reason"] == "binary_missing"

    summary = summarize_native_ledger(tmp_path)
    assert summary["invoked"] == 2
    assert summary["native_count"] == 1
    assert summary["python_fallback_count"] == 1
    assert summary["fallback_reasons"] == {"binary_missing": 1}
    assert summary["total_saved_ms"] == pytest.approx(80.0)


def test_dispatcher_fails_closed_to_python_when_binary_absent(tmp_path: Path) -> None:
    empty_bin_root = tmp_path / "empty_native_bin"
    empty_bin_root.mkdir()
    dispatcher = NativeHotPathDispatcher(
        tmp_path,
        install_root=empty_bin_root,
        search_path=False,
    )
    result = dispatcher.dispatch(
        "bus-comms",
        ["status"],
        fallback_fn=lambda: {"ok": True, "source": "python"},
    )
    assert result.used_native is False
    assert result.fallback_used is True
    assert result.value == {"ok": True, "source": "python"}
    data = result.to_dict()
    assert data["execution_mode"] == "python_fallback"
    assert data["fallback_reason"] != ""
    assert "binary_unavailable" in data["fallback_reason"]


def test_cost_cmd_json_and_text_report_four_system_roi(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record_native_invocation(
        tmp_path,
        target="autopilot",
        used_native=True,
        elapsed_ms=10.0,
        python_baseline_ms=90.0,
    )
    record_native_invocation(
        tmp_path,
        target="hooks",
        used_native=False,
        elapsed_ms=15.0,
        python_baseline_ms=60.0,
        fallback_reason="binary_missing",
    )

    json_args = argparse.Namespace(repo=str(tmp_path), since="all", json=True)
    assert cmd_cost(json_args) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["s0_cutover"]["default_on"] is True
    assert payload["s0_cutover"]["targets"] == {"bus": True, "autopilot": True, "hooks": True}
    assert payload["s0_cutover"]["native_count"] == 1
    assert payload["s0_cutover"]["python_fallback_count"] == 1
    assert payload["s0_cutover"]["fallback_reasons"] == {"binary_missing": 1}
    assert payload["s0_cutover"]["total_saved_ms"] == pytest.approx(80.0)

    four_sys = payload["four_system_roi"]
    required_systems = {
        "s0_blood",
        "s1_hosted_jev",
        "s2a_openrouter_floor",
        "s2b_swarm",
    }
    assert required_systems.issubset(four_sys.keys())
    assert four_sys["s0_blood"]["marginal_token_cost_usd"] == 0.0
    assert payload["assumptions"]
    assert payload["unmetered_providers"]

    text_args = argparse.Namespace(repo=str(tmp_path), since="all", json=False)
    assert cmd_cost(text_args) == 0
    out_text = capsys.readouterr().out
    assert "Pure-Blood S0 Default-ON Cutover & 4-System ROI" in out_text
    assert "S0 Blood $0" in out_text
    assert "S1 Hosted Jev" in out_text
    assert "S2a OpenRouter :floor" in out_text
    assert "S2b Swarm" in out_text
    assert "Assumptions:" in out_text
    assert "Unmetered Providers:" in out_text
