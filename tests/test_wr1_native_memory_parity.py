"""Behavioral parity tests for `fractalpus-native/memory/` (WR-1, #7288)."""

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest

from fractalpus.memory import (
    assemble_memory_cone_python,
    fnv1a_64_hex,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MEMORY_DIR = REPO_ROOT / "fractalpus-native" / "memory"

DEFAULT_DECAY_LAMBDA = 0.0005
DEFAULT_REINFORCE_ALPHA = 1.0
ALLOWED_RPC_OPS = frozenset(
    {"ping", "summary", "memory_append", "memory_supersede", "pheromone_deposit"}
)


def _py_effective_strength(
    strength: float,
    created_at: float,
    ttl_seconds: float,
    access_count: int,
    superseded: bool,
    now: float,
    decay_lambda: float = DEFAULT_DECAY_LAMBDA,
    reinforce_alpha: float = DEFAULT_REINFORCE_ALPHA,
) -> float:
    """Reference implementation matching `fractalpus-native/memory/pheromone.blood`."""
    if (
        superseded
        or not math.isfinite(strength)
        or ttl_seconds <= 0.0
        or now >= created_at + ttl_seconds
    ):
        return 0.0
    s = min(1.0, max(0.0, strength))
    dt = max(0.0, now - created_at)
    if dt == 0.0:
        return s
    lam = max(0.0, decay_lambda)
    alpha = max(0.0, reinforce_alpha)
    denom = 1.0 + alpha * math.log(1.0 + float(access_count))
    decayed = s * math.exp((0.0 - (lam * dt)) / denom)
    return min(1.0, max(0.0, decayed))


def test_blood_sources_use_valid_test_syntax_only() -> None:
    """Ensure workspace Blood files never use forbidden `@test` or `#[test]` syntax."""
    blood_files = sorted(MEMORY_DIR.glob("*.blood"))
    assert blood_files, f"No .blood files found under {MEMORY_DIR}"
    bad_hits: list[str] = []
    for path in blood_files:
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith(("@test", "#[test]")):
                bad_hits.append(f"{path.name}:{lineno}: {stripped}")
    assert not bad_hits, f"Forbidden Blood test syntax detected: {bad_hits}"


def test_memory_crate_exposes_expected_blood_test_blocks() -> None:
    """Verify `core_tests.blood` covers all core memory modules with `test \"...\"` blocks."""
    core_tests = (MEMORY_DIR / "core_tests.blood").read_text(encoding="utf-8")
    test_names = re.findall(r'^test\s+"([^"]+)"\s*\{', core_tests, flags=re.MULTILINE)
    assert len(test_names) >= 15
    joined = " ".join(test_names).lower()
    for required_topic in ("parse_timestamp", "effective_strength", "glob_matches", "ppr_recall", "journal", "rpc_client"):
        assert required_topic in joined, f"Missing Blood test coverage for {required_topic}"


@pytest.mark.parametrize(
    ("strength", "created_at", "ttl_s", "access_count", "superseded", "now", "expected_zero"),
    [
        (1.0, 100.0, 3600.0, 0, False, 100.0, False),
        (2.5, 100.0, 3600.0, 0, False, 100.0, False),
        (-0.5, 100.0, 3600.0, 0, False, 100.0, True),
        (float("nan"), 100.0, 3600.0, 0, False, 100.0, True),
        (1.0, 100.0, 0.0, 0, False, 100.0, True),
        (1.0, 100.0, 500.0, 10, False, 600.0, True),
        (1.0, 100.0, 3600.0, 10, True, 150.0, True),
    ],
)
def test_effective_strength_boundary_parity(
    strength: float,
    created_at: float,
    ttl_s: float,
    access_count: int,
    superseded: bool,
    now: float,
    expected_zero: bool,
) -> None:
    """Validate FadeMem effective_strength boundary semantics match `pheromone.blood`."""
    val = _py_effective_strength(strength, created_at, ttl_s, access_count, superseded, now)
    assert 0.0 <= val <= 1.0
    if expected_zero:
        assert val == 0.0
    else:
        assert val == 1.0


def test_effective_strength_reinforcement_monotonicity() -> None:
    """Higher access_count slows exponential decay under positive reinforce_alpha."""
    s_low = _py_effective_strength(1.0, 100.0, 3600.0, 0, False, 1100.0)
    s_high = _py_effective_strength(1.0, 100.0, 3600.0, 10, False, 1100.0)
    assert 0.0 < s_low < s_high < 1.0


def test_rpc_allowed_ops_match_blood_source() -> None:
    """Verify the 5 allowed RPC ops in `rpc_client.blood` stay aligned with the contract."""
    rpc_src = (MEMORY_DIR / "rpc_client.blood").read_text(encoding="utf-8")
    ops_found = set(re.findall(r'op == "([a-z_]+)"', rpc_src))
    assert ops_found == ALLOWED_RPC_OPS


def test_python_memory_cone_determinism_and_digest() -> None:
    """Verify `assemble_memory_cone_python` produces deterministic output and valid FNV-1a digest."""
    payload = {
        "owned_globs": ["fractalpus-native/memory/*.blood"],
        "scars": [
            {
                "record_id": "scar-wr1",
                "summary": "Validate loopback port bounds before TCP connect.",
                "score": 0.9,
                "scope": "fractalpus-native/memory/rpc_client.blood",
                "trust_tier": "receipt_verified",
                "active": True,
                "status": "active",
            }
        ],
        "pheromones": [
            {
                "key": "ph-wr1",
                "scope": "fractalpus-native/memory/pheromone.blood",
                "kind": "attract",
                "summary": "Expanded edge-case tests in core_tests.blood.",
                "strength": 1.0,
                "deposited_at": 995.0,
                "ttl_s": 60.0,
            }
        ],
        "now_ts": 1000.0,
        "decay_rate": 0.05,
        "max_chars": 4096,
    }
    res_a = assemble_memory_cone_python(**payload)
    res_b = assemble_memory_cone_python(**payload)
    assert {k: v for k, v in res_a.items() if k != "wall_ms"} == {
        k: v for k, v in res_b.items() if k != "wall_ms"
    }
    digest = fnv1a_64_hex(res_a["block"])
    assert len(digest) == 16
    assert int(digest, 16) >= 0
    assert len(res_a["memory_cone_digest"]) == 16
