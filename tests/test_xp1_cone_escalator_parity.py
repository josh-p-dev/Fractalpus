"""Parity and contract tests for XP-1 (#7466) cone_escalator.blood."""

from __future__ import annotations

import pathlib

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CONE_DIR = REPO_ROOT / "fractalpus-native" / "conflict_cone_s0"
ESCALATOR_BLOOD = CONE_DIR / "src" / "cone_escalator.blood"
MAIN_BLOOD = CONE_DIR / "src" / "main.blood"
TESTS_BLOOD = CONE_DIR / "tests" / "conflict_cone_s0_tests.blood"


def test_cone_escalator_source_contract() -> None:
    text = ESCALATOR_BLOOD.read_text(encoding="utf-8")
    assert "namespace conflict_cone_s0" in text
    assert "pub mod " not in text
    assert "#[test]" not in text
    assert "@test" not in text
    for banned in ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS", "clamp_"):
        assert banned not in text
    assert "pub struct ConeEscalatorRequest" in text
    assert "pub struct ConeIntersection" in text
    assert "pub struct ConeEscalatorResponse" in text
    assert "pub fn escalate_cones(" in text
    assert "analyze_conflict_cones(" in text


def test_cone_escalator_wired_in_main_cli() -> None:
    text = MAIN_BLOOD.read_text(encoding="utf-8")
    assert 'op_req.op == "escalate_cones"' in text
    assert 'op_req.op == "cone_escalator"' in text
    assert "escalate_cones(req)" in text
    assert "ConeEscalatorRequest" in text


def test_cone_escalator_blood_tests_present() -> None:
    text = TESTS_BLOOD.read_text(encoding="utf-8")
    assert "#[test]" not in text
    assert "@test" not in text
    assert 'test "cone escalator clear when lanes are disjoint"' in text
    assert 'test "cone escalator escalates direct write overlap"' in text
    assert 'test "cone escalator warns on light cross-lane symbol edge"' in text
    assert "pub fn test_cone_escalator_empty_lanes_clear() -> u8" in text
