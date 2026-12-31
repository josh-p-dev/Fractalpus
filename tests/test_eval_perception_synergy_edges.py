"""Behavioral edge tests for eval self-perception and synergy wave injector."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.eval.self_perception import (
    OrganPerceptionNode,
    PriorArtOverlapReceipt,
    SelfPerceptionSnapshot,
    compute_prior_art_receipt,
    snapshot_self_perception,
)
from fractalpus.eval.synergy_wave_injector import (
    SynergyProposal,
    synthesize_synergies,
)


def test_self_perception_baseline_snapshot(tmp_path: Path) -> None:
    pkg = tmp_path / "demo_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "radar_scan.py").write_text("VALUE = 1\n", encoding="utf-8")
    (pkg / "voi_planner.py").write_text("import demo_pkg.radar_scan\n", encoding="utf-8")
    (pkg / "wave_injector.py").write_text(
        "import demo_pkg.radar_scan\nimport demo_pkg.voi_planner\n",
        encoding="utf-8",
    )

    snap = snapshot_self_perception(tmp_path)
    assert snap.total_organs == 3
    assert 0.0 <= snap.utilization_ratio <= 1.0
    as_dict = snap.to_dict()
    assert as_dict["total_organs"] == 3
    assert len(as_dict["organs"]) == 3


@pytest.mark.parametrize("bad_ratio", [float("nan"), float("inf"), float("-inf"), -0.01, 1.01, True, "0.5"])
def test_snapshot_rejects_non_finite_or_out_of_range_ratio(bad_ratio: object) -> None:
    with pytest.raises((ValueError, TypeError), match="utilization_ratio"):
        SelfPerceptionSnapshot(
            root=".",
            total_organs=0,
            active_organs=0,
            underutilized_organs=0,
            unrealized_potential_organs=0,
            utilization_ratio=bad_ratio,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"organ_name": "", "file_path": "a.py", "domain": "eval", "caller_count": 0, "hollow_stub_count": 0, "status": "ACTIVE"},
        {"organ_name": "a", "file_path": "   ", "domain": "eval", "caller_count": 0, "hollow_stub_count": 0, "status": "ACTIVE"},
        {"organ_name": "a", "file_path": "a.py", "domain": "", "caller_count": 0, "hollow_stub_count": 0, "status": "ACTIVE"},
        {"organ_name": "a", "file_path": "a.py", "domain": "eval", "caller_count": -1, "hollow_stub_count": 0, "status": "ACTIVE"},
        {"organ_name": "a", "file_path": "a.py", "domain": "eval", "caller_count": True, "hollow_stub_count": 0, "status": "ACTIVE"},
        {"organ_name": "a", "file_path": "a.py", "domain": "eval", "caller_count": 0, "hollow_stub_count": -1, "status": "ACTIVE"},
        {"organ_name": "a", "file_path": "a.py", "domain": "eval", "caller_count": 0, "hollow_stub_count": 0, "status": "UNKNOWN"},
        {"organ_name": "a", "file_path": "a.py", "domain": "eval", "caller_count": 0, "hollow_stub_count": 0, "status": "ACTIVE", "capabilities": ("",)},
    ],
)
def test_organ_perception_node_fail_closed(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        OrganPerceptionNode(**kwargs)  # type: ignore[arg-type]


def test_prior_art_receipt_and_snapshot_path_fail_closed(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="documents"):
        compute_prior_art_receipt("not-a-sequence")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="documents\\[0\\]"):
        compute_prior_art_receipt([123])  # type: ignore[list-item]
    with pytest.raises(TypeError, match="bridge_available"):
        PriorArtOverlapReceipt(
            bridge_available="yes",  # type: ignore[arg-type]
            checked_documents=0,
            passed=True,
            citation_count=0,
        )
    with pytest.raises(ValueError, match="root"):
        snapshot_self_perception("   ")
    with pytest.raises(FileNotFoundError):
        snapshot_self_perception(tmp_path / "missing_dir")
    f = tmp_path / "file.py"
    f.write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        snapshot_self_perception(f)


def test_synthesize_synergies_baseline_triad() -> None:
    organs = [
        OrganPerceptionNode("reopen_radar", "a/reopen_radar.py", "eval", 1, 0, "UNDERUTILIZED", ("perception",)),
        OrganPerceptionNode("belief_dag", "b/belief_dag.py", "reasoning", 0, 0, "UNREALIZED_POTENTIAL", ("reasoning",)),
        OrganPerceptionNode("voi_planner", "c/voi_planner.py", "actuation", 1, 0, "UNDERUTILIZED", ("actuation",)),
    ]
    proposals = synthesize_synergies(organs, min_leverage=0.70)
    assert proposals
    top = proposals[0]
    assert top.archetype == "epistemic_reopen_triage_triad"
    assert top.arity == 3
    assert 0.0 <= top.behavioral_leverage <= 1.0


@pytest.mark.parametrize("bad_leverage", [float("nan"), float("inf"), float("-inf"), -0.1, 1.5, True, "0.7"])
def test_synergy_rejects_invalid_leverage(bad_leverage: object) -> None:
    organs = [
        OrganPerceptionNode("radar", "a/radar.py", "a", 1, 0, "ACTIVE", ("perception",)),
        OrganPerceptionNode("planner", "b/planner.py", "b", 1, 0, "ACTIVE", ("reasoning",)),
    ]
    with pytest.raises((ValueError, TypeError), match="min_leverage"):
        synthesize_synergies(organs, min_leverage=bad_leverage)  # type: ignore[arg-type]

    with pytest.raises((ValueError, TypeError), match="behavioral_leverage"):
        SynergyProposal(
            proposal_id="p1",
            arity=2,
            organs=("radar", "planner"),
            organ_files=("a/radar.py", "b/planner.py"),
            archetype="test_pair",
            behavioral_leverage=bad_leverage,  # type: ignore[arg-type]
            rationale="valid rationale",
            suggested_wave_action="valid action",
        )


def test_synergy_proposal_and_source_fail_closed() -> None:
    with pytest.raises(TypeError, match="source"):
        synthesize_synergies("invalid")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="source\\[0\\]"):
        synthesize_synergies([{"organ_name": "spoofed"}])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="arity"):
        SynergyProposal(
            proposal_id="p1",
            arity=1,
            organs=("only_one",),
            organ_files=("a.py",),
            archetype="bad",
            behavioral_leverage=0.8,
            rationale="bad",
            suggested_wave_action="bad",
        )
    with pytest.raises(ValueError, match="lengths must match arity"):
        SynergyProposal(
            proposal_id="p2",
            arity=2,
            organs=("a", "b"),
            organ_files=("a.py",),
            archetype="bad",
            behavioral_leverage=0.8,
            rationale="bad",
            suggested_wave_action="bad",
        )
