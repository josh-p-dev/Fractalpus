"""Edge-case & fail-closed validation tests for triad and cross-app composers."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from fractalpus.smartscripts.cross_app_composer import CrossAppSmartScriptComposer
from fractalpus.smartscripts.triad_composer import (
    TriadComposerEngine,
    TriadComposerError,
)


@dataclass(frozen=True)
class _FakeApp:
    app_id: str
    display_name: str
    domain: str
    channels: tuple[str, ...]


@dataclass(frozen=True)
class _FakeRegistry:
    apps: tuple[_FakeApp, ...]


def test_triad_rejects_unknown_step_tier_instead_of_silent_drop() -> None:
    manifest = {
        "skill_id": "bad_tier_skill",
        "steps": [
            {"id": "step_bogus", "tier": "S9", "step_kind": "python_callable"},
        ],
    }
    engine = TriadComposerEngine()
    with pytest.raises(TriadComposerError, match="invalid tier"):
        engine.execute(manifest)


def test_triad_rejects_inverted_s1_thresholds() -> None:
    manifest = {
        "skill_id": "inverted_thresholds",
        "triad_meta": {
            "s1_hold_threshold": 0.90,
            "s1_act_threshold": 0.50,
        },
        "steps": [
            {"id": "s0", "tier": "S0", "default_output": {"ok": True}},
        ],
    }
    engine = TriadComposerEngine()
    with pytest.raises(TriadComposerError, match="s1_hold_threshold"):
        engine.execute(manifest)


def test_triad_rejects_non_mapping_triad_meta() -> None:
    manifest = {
        "skill_id": "bad_meta",
        "triad_meta": ["not", "a", "mapping"],
        "steps": [],
    }
    engine = TriadComposerEngine()
    with pytest.raises(TriadComposerError, match="triad_meta"):
        engine.execute(manifest)


def test_triad_rejects_empty_sub_smartscript_reference() -> None:
    manifest = {
        "skill_id": "empty_sub_ref",
        "steps": [
            {"id": "call_empty", "tier": "S0", "step_kind": "sub_smartscript", "sub_smartscript": "   "},
        ],
    }
    engine = TriadComposerEngine()
    with pytest.raises(TriadComposerError, match="sub_smartscript"):
        engine.execute(manifest)


def test_cross_app_composer_rejects_duplicate_app_ids() -> None:
    registry = _FakeRegistry(
        apps=(
            _FakeApp(app_id="editor_a", display_name="Editor A", domain="code", channels=("uia",)),
            _FakeApp(app_id="editor_a", display_name="Editor A Dup", domain="code", channels=("uia",)),
        )
    )
    composer = CrossAppSmartScriptComposer(registry=registry)
    with pytest.raises(ValueError, match="Duplicate app_id"):
        composer.compose("open editor_a and save")


def test_cross_app_composer_rejects_empty_app_id() -> None:
    registry = _FakeRegistry(
        apps=(
            _FakeApp(app_id="  ", display_name="Unnamed App", domain="code", channels=("uia",)),
        )
    )
    composer = CrossAppSmartScriptComposer(registry=registry)
    with pytest.raises(ValueError, match="non-empty string 'app_id'"):
        composer.compose("open unnamed app")


def test_cross_app_composer_valid_disjoint_apps_compose_cleanly() -> None:
    registry = _FakeRegistry(
        apps=(
            _FakeApp(app_id="daw_alpha", display_name="DAW Alpha", domain="audio", channels=("osc", "uia")),
            _FakeApp(app_id="browser_beta", display_name="Browser Beta", domain="browser", channels=("cdp",)),
        )
    )
    composer = CrossAppSmartScriptComposer(registry=registry)
    receipt = composer.compose("mix track in daw_alpha and upload via browser_beta")
    assert receipt.selected_apps == ("daw_alpha", "browser_beta")
    assert len(receipt.lanes) == 2
    assert receipt.lanes[0].lane_id != receipt.lanes[1].lane_id
    assert len(receipt.handoffs) == 1
