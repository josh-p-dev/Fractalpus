"""Parity and hygiene tests for fractalpus-native pheromone_decay_s0 half_life_scorer."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "pheromone_decay_s0"
SCORER_BLOOD = CRATE_DIR / "src" / "half_life_scorer.blood"
BLOOD_LOCATOR = REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"

FORBIDDEN_CAP_TOKENS = ("HARD_CAP_", "MAX_WORKERS")
FORBIDDEN_TEST_ATTRS = ("#[test]", "@test")


def ref_decay_weight(weight: float, age_s: float, half_life_s: float) -> float:
    """Reference exponential half-life decay weight."""
    if half_life_s <= 0.0:
        msg = "half_life_s must be positive"
        raise ValueError(msg)
    if age_s <= 0.0:
        return weight
    return weight * math.exp(-math.log(2.0) * age_s / half_life_s)


def ref_staleness_multiplier(age_s: float, half_life_s: float) -> float:
    """Reference hyperbolic staleness multiplier in (0.0, 1.0]."""
    if half_life_s <= 0.0:
        msg = "half_life_s must be positive"
        raise ValueError(msg)
    if age_s <= 0.0:
        return 1.0
    return 1.0 / (1.0 + age_s / half_life_s)


def ref_staleness_weighted_score(weight: float, age_s: float, half_life_s: float) -> float:
    """Reference combined decay weight and staleness multiplier score."""
    return ref_decay_weight(weight, age_s, half_life_s) * ref_staleness_multiplier(
        age_s, half_life_s
    )


def _locate_blood_compiler() -> str | None:
    """Locate the Blood compiler via blood_locator.py or PATH fallback."""
    if BLOOD_LOCATOR.is_file():
        proc = subprocess.run(
            [sys.executable, "-B", str(BLOOD_LOCATOR), "--json", "--tool", "blood"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            try:
                payload = json.loads(proc.stdout)
            except json.JSONDecodeError:
                payload = {}
            if isinstance(payload, dict):
                candidate = (
                    payload.get("blood")
                    or payload.get("path")
                    or (payload.get("tools") or {}).get("blood")
                )
                if isinstance(candidate, dict):
                    candidate = candidate.get("path")
                if isinstance(candidate, str) and Path(candidate).is_file():
                    return candidate
    return shutil.which("blood")


def test_ref_half_life_halving() -> None:
    weight = 10.0
    half_life = 60.0
    assert math.isclose(ref_decay_weight(weight, half_life, half_life), weight * 0.5, rel_tol=1e-12)
    assert math.isclose(
        ref_decay_weight(weight, 2.0 * half_life, half_life), weight * 0.25, rel_tol=1e-12
    )
    assert math.isclose(
        ref_staleness_multiplier(half_life, half_life), 0.5, rel_tol=1e-12
    )
    assert math.isclose(
        ref_staleness_weighted_score(weight, half_life, half_life),
        weight * 0.25,
        rel_tol=1e-12,
    )


def test_ref_negative_age_clamping() -> None:
    weight = 4.5
    half_life = 30.0
    assert ref_decay_weight(weight, -10.0, half_life) == weight
    assert ref_decay_weight(weight, 0.0, half_life) == weight
    assert ref_staleness_multiplier(-10.0, half_life) == 1.0
    assert ref_staleness_multiplier(0.0, half_life) == 1.0
    assert ref_staleness_weighted_score(weight, -5.0, half_life) == weight


def test_ref_monotonic_decay_and_bounds() -> None:
    weight = 8.0
    half_life = 15.0
    ages = [0.0, 1.0, 5.0, 15.0, 30.0, 120.0]
    decays = [ref_decay_weight(weight, age, half_life) for age in ages]
    mults = [ref_staleness_multiplier(age, half_life) for age in ages]
    scores = [ref_staleness_weighted_score(weight, age, half_life) for age in ages]

    assert all(decays[i] >= decays[i + 1] for i in range(len(decays) - 1))
    assert all(mults[i] >= mults[i + 1] for i in range(len(mults) - 1))
    assert all(scores[i] >= scores[i + 1] for i in range(len(scores) - 1))
    assert all(0.0 < m <= 1.0 for m in mults)


@pytest.mark.parametrize("bad_half_life", [0.0, -1.0, -100.0])
def test_ref_invalid_half_life_rejected(bad_half_life: float) -> None:
    with pytest.raises(ValueError, match="half_life_s"):
        ref_decay_weight(1.0, 10.0, bad_half_life)
    with pytest.raises(ValueError, match="half_life_s"):
        ref_staleness_multiplier(10.0, bad_half_life)
    with pytest.raises(ValueError, match="half_life_s"):
        ref_staleness_weighted_score(1.0, 10.0, bad_half_life)


def test_half_life_scorer_blood_exists_and_hygienic() -> None:
    assert SCORER_BLOOD.is_file(), f"Missing Blood source file: {SCORER_BLOOD}"
    source = SCORER_BLOOD.read_text(encoding="utf-8")
    for token in FORBIDDEN_CAP_TOKENS:
        assert token not in source, f"Forbidden INVENTED_CAP token {token!r} in {SCORER_BLOOD}"
    for attr in FORBIDDEN_TEST_ATTRS:
        assert attr not in source, f"Forbidden test attribute {attr!r} in {SCORER_BLOOD}"


def test_blood_test_pheromone_decay_s0() -> None:
    blood = _locate_blood_compiler()
    if blood is None:
        pytest.skip("Blood compiler not available in environment")
    proc = subprocess.run(
        [blood, "test", "pheromone_decay_s0"],
        cwd=str(CRATE_DIR),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"blood test failed (exit {proc.returncode}):\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
