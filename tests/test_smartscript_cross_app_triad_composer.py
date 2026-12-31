"""Behavioral tests for fail-closed cross-app and triad composer validation."""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from fractalpus.smartscripts.cross_app_composer import CrossAppSmartScriptComposer
from fractalpus.smartscripts.triad_composer import (
    TriadComposerEngine,
    TriadComposerError,
    _output_signals_ambiguity,
)


def _sample_app(app_id: str = "demo_app", display_name: str = "Demo App") -> SimpleNamespace:
    return SimpleNamespace(
        app_id=app_id,
        display_name=display_name,
        domain="desktop",
        channels=("uia",),
    )


def test_cross_app_rejects_empty_goal_and_planner_model() -> None:
    composer = CrossAppSmartScriptComposer(
        registry=SimpleNamespace(apps=[_sample_app()]),
        planner_model="   ",
    )
    with pytest.raises(ValueError, match="goal must be a non-empty string"):
        composer.compose("   ")

    with pytest.raises(ValueError, match="planner_model must be a non-empty string"):
        composer.compose("open demo app")


def test_cross_app_rejects_missing_or_empty_registry() -> None:
    composer = CrossAppSmartScriptComposer(registry=None)
    with pytest.raises(ValueError, match="No DiscoveryReceipt registry provided"):
        composer.compose("open demo app")

    with pytest.raises(ValueError, match="registry must expose an 'apps' sequence"):
        composer.compose("open demo app", registry=SimpleNamespace())

    with pytest.raises(ValueError, match="registry contains no apps"):
        composer.compose("open demo app", registry=SimpleNamespace(apps=[]))


def test_cross_app_composes_valid_registry_without_errors() -> None:
    registry = SimpleNamespace(apps=[_sample_app("alpha", "Alpha"), _sample_app("beta", "Beta")])
    composer = CrossAppSmartScriptComposer(registry=registry)
    receipt = composer.compose("coordinate alpha and beta")
    assert receipt.selected_apps == ("alpha", "beta")
    assert len(receipt.lanes) == 2
    assert len(receipt.handoffs) == 1
    assert receipt.dag_sha256


def test_triad_rejects_invalid_max_depth() -> None:
    for bad in (-1, True, "3"):
        with pytest.raises(ValueError, match="max_depth"):
            TriadComposerEngine(max_depth=bad)  # type: ignore[arg-type]


def test_triad_rejects_nan_inf_and_out_of_range_thresholds() -> None:
    engine = TriadComposerEngine()
    for bad in (math.nan, math.inf, -math.inf, -0.1, 1.5, True):
        manifest = {
            "skill_id": "bad_thresh",
            "triad_meta": {"s0_confidence_threshold": bad},
            "steps": [],
        }
        with pytest.raises(TriadComposerError, match="s0_confidence_threshold"):
            engine.execute(manifest)


def test_triad_nan_confidence_escalates_fail_closed() -> None:
    assert _output_signals_ambiguity({"confidence": math.nan}, 0.8) is True
    assert _output_signals_ambiguity({"confidence": math.inf}, 0.8) is True
    assert _output_signals_ambiguity({"confidence": 0.95}, 0.8) is False


def test_triad_rejects_malformed_steps_and_input_bindings() -> None:
    engine = TriadComposerEngine()
    with pytest.raises(TriadComposerError, match="'steps' must be a list"):
        engine.execute({"skill_id": "bad_steps_type", "steps": "not-a-list"})

    with pytest.raises(TriadComposerError, match=r"step\[0\] must be a mapping"):
        engine.execute({"skill_id": "bad_step_item", "steps": ["not-a-dict"]})

    with pytest.raises(TriadComposerError, match="input_bindings must be a mapping"):
        engine.execute(
            {
                "skill_id": "bad_bindings",
                "steps": [{"id": "s0", "tier": "S0", "input_bindings": ["bad"]}],
            }
        )
