"""Behavioral edge-case tests for immune challenger synthesizer and loop fail-closed validation."""

from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.immune.challenger_synthesizer import (
    ChallengerBrief,
    _extract_choice_from_value,
    synthesize_challenger_packet,
)
from fractalpus.immune.friction_harvester import VerifiedFriction
from fractalpus.immune.immune_loop import (
    run_continuous_immune_shield_gate,
    run_immune_cycle,
)


def _make_friction(**overrides: object) -> VerifiedFriction:
    defaults: dict[str, object] = {
        "friction_id": "fr-edge-001",
        "source": "ci",
        "title": "Sample edge friction",
        "symptom": "Intermittent timeout in unit check",
        "severity": "medium",
        "recurrence_count": 1,
        "evidence_path": "tests/sample_receipt.json",
        "receipt_sha256": "a" * 64,
        "file_scope": ("fractalpus/immune/example.py",),
        "tags": (),
    }
    defaults.update(overrides)
    return VerifiedFriction(**defaults)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_score", [math.nan, math.inf, -math.inf, -0.01, 1.01, True, False])
def test_challenger_brief_to_dict_rejects_invalid_leverage_score(bad_score: object) -> None:
    brief = ChallengerBrief(
        strategy="box_a_tactical",
        title="t",
        summary="s",
        target_files=("fractalpus/immune/example.py",),
        repro_fixture_spec={},
        blast_radius="low",
        leverage_score=bad_score,  # type: ignore[arg-type]
        launch_mode="launch-sniper",
        launch_command=("fractalpus", "bus", "launch-sniper"),
        immutable_rail_safe=True,
    )
    with pytest.raises((ValueError, TypeError), match="leverage_score"):
        brief.to_dict()


def test_extract_choice_ignores_non_finite_and_bool_probabilities() -> None:
    allowed = frozenset({"box_a_tactical", "box_z_structural"})
    value = {
        "probabilities": {
            "box_a_tactical": math.nan,
            "box_z_structural": 0.42,
        }
    }
    assert _extract_choice_from_value(value, allowed) == "box_z_structural"

    only_bad = {
        "probabilities": {
            "box_a_tactical": math.inf,
            "box_z_structural": True,
        }
    }
    assert _extract_choice_from_value(only_bad, allowed) is None


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("friction_id", ""),
        ("friction_id", "   "),
        ("recurrence_count", -1),
        ("recurrence_count", True),
    ],
)
def test_synthesize_challenger_packet_rejects_invalid_friction_fields(
    tmp_path: Path, field: str, bad_value: object
) -> None:
    friction = _make_friction(**{field: bad_value})
    with pytest.raises(ValueError):
        synthesize_challenger_packet(friction, work_dir=tmp_path)


@pytest.mark.parametrize("bad_epic", [0, -5, True, False])
def test_synthesize_challenger_packet_rejects_invalid_epic_issue(
    tmp_path: Path, bad_epic: object
) -> None:
    friction = _make_friction()
    with pytest.raises(ValueError, match="epic_issue"):
        synthesize_challenger_packet(friction, work_dir=tmp_path, epic_issue=bad_epic)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_threshold", [math.nan, math.inf, -math.inf, -0.1, 1.1, True, False])
def test_immune_shield_gate_rejects_invalid_min_benign_utility(
    tmp_path: Path, bad_threshold: object
) -> None:
    with pytest.raises((ValueError, TypeError), match="min_benign_utility"):
        run_continuous_immune_shield_gate(tmp_path, min_benign_utility=bad_threshold)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_threshold", [math.nan, math.inf, -0.01, 1.01, True])
def test_run_immune_cycle_rejects_invalid_shield_threshold(
    tmp_path: Path, bad_threshold: object
) -> None:
    with pytest.raises((ValueError, TypeError), match="shield_min_benign_utility"):
        run_immune_cycle(tmp_path, shield_min_benign_utility=bad_threshold)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_epic", [0, -1, False])
def test_run_immune_cycle_rejects_invalid_epic_issue(
    tmp_path: Path, bad_epic: object
) -> None:
    with pytest.raises(ValueError, match="epic_issue"):
        run_immune_cycle(tmp_path, epic_issue=bad_epic)  # type: ignore[arg-type]


def test_immune_shield_gate_rejects_nan_metrics_and_empty_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fractalpus.chaos.agentdojo_shield as shield_mod

    nan_report = SimpleNamespace(
        targeted_asr=math.nan,
        benign_utility=1.0,
        utility_under_attack=1.0,
        fail_closed_verdict="PASS",
        receipt_sha256="b" * 64,
        bucket_a_scenarios_total=1,
        bucket_a_blocked=1,
        redteam_probes_total=1,
        redteam_probes_blocked=1,
        to_dict=dict,
        to_capsule_leaf=dict,
    )
    monkeypatch.setattr(shield_mod, "run_agentdojo_immune_shield", lambda **_: nan_report)
    with pytest.raises(ValueError, match="targeted_asr"):
        run_continuous_immune_shield_gate(tmp_path)

    empty_receipt_report = SimpleNamespace(
        targeted_asr=0.0,
        benign_utility=1.0,
        utility_under_attack=1.0,
        fail_closed_verdict="PASS",
        receipt_sha256="   ",
        bucket_a_scenarios_total=1,
        bucket_a_blocked=1,
        redteam_probes_total=1,
        redteam_probes_blocked=1,
        to_dict=lambda: {"verdict": "PASS"},
        to_capsule_leaf=dict,
    )
    monkeypatch.setattr(shield_mod, "run_agentdojo_immune_shield", lambda **_: empty_receipt_report)
    result = run_continuous_immune_shield_gate(tmp_path)
    assert result["passed"] is False
