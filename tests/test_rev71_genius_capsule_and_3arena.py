"""Behavioral pytest suite for OURO05 3-Arena League exports and e-value contrasts.

Dead ``fractalpus.tablets_federated.{genius_capsule,capsule_runner,signing}``
tests were exorcised in SING-4B (#9735).
"""

from __future__ import annotations

import pytest

import benchmarks.ouroboros_3arena as arena_pkg
from benchmarks.ouroboros_3arena import league_runner

_CANONICAL_ARMS = (
    "A_cold_single_shot",
    "B_fractalpus_full",
    "C_static_prompt",
    "D_genius_capsule_transplant",
    "E_wiped_baseline",
)


class TestLeagueRunnerAndExports:
    """Behavioral tests for ``benchmarks.ouroboros_3arena.league_runner``."""

    def test_package_exports_present_and_callable(self) -> None:
        for attr in (
            "ARM_IDS",
            "build_ghost_studio_capsule",
            "build_hidden_physics_capsule",
            "build_oss_arena_capsule",
            "compute_evalue_contrast",
            "ghost_studio_arena",
            "hidden_physics_arena",
            "league_runner",
            "oss_arena",
            "run_3arena_league",
            "run_two_wave_experiment",
        ):
            assert hasattr(arena_pkg, attr), f"Missing export {attr!r}"
        for arm in _CANONICAL_ARMS:
            assert arm in arena_pkg.ARM_IDS

    def test_compute_evalue_contrast_behavior(self) -> None:
        strong = league_runner.compute_evalue_contrast(
            "strong",
            [1.0] * 12,
            [0.0] * 12,
            alpha=0.05,
        )
        assert strong["e_value"] >= (1.0 / 0.05)
        assert strong["rejected_null"] is True

        null_case = league_runner.compute_evalue_contrast(
            "null",
            [0.5] * 10,
            [0.5] * 10,
            alpha=0.05,
        )
        assert null_case["rejected_null"] is False

        with pytest.raises(ValueError):
            league_runner.compute_evalue_contrast("empty", [], [])
        with pytest.raises(ValueError):
            league_runner.compute_evalue_contrast("mismatch", [1.0, 0.5], [1.0])
