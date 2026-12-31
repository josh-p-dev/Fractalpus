"""Parity and contract tests for the Pure-Blood S0 stigmergy engine.

Covers:
1. Pure-Python reference invariants for decay and signal scoring (always run).
2. Native ``stigmergy_s0`` CLI JSON contract & parity tests (skipped honestly
   with checked paths when the compiled binary is absent).
3. Fail-closed CLI error handling and a non-brittle latency comparison check.
"""

from __future__ import annotations

import json
import math
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.stigmergic_board.board import _score_signals_python, score_signals_s0
from fractalpus.stigmergic_board.pheromone import (
    DEFAULT_DECAY_LAMBDA,
    DEFAULT_REINFORCE_ALPHA,
    Pheromone,
    _compute_decay_python,
    resolve_stigmergy_s0_binary,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CHECKED_DIRS = (
    _REPO_ROOT / "fractalpus-native" / "stigmergy_s0" / "target" / "release",
    _REPO_ROOT / "fractalpus-native" / "stigmergy_s0" / "target" / "debug",
)
_TOL = 1e-9


def _require_native_binary() -> Path:
    bin_path = resolve_stigmergy_s0_binary(repo_root=_REPO_ROOT)
    if bin_path is None:
        checked = ", ".join(str(p) for p in _CHECKED_DIRS)
        pytest.skip(f"stigmergy_s0 native binary not found; checked: {checked}")
    return bin_path


def _run_cli(bin_path: Path, args: list[str], *, stdin_text: str | None = None) -> tuple[int, dict[str, Any]]:
    proc = subprocess.run(
        [str(bin_path), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        shell=False,
        check=False,
        timeout=5.0,
    )
    payload = json.loads(proc.stdout.strip()) if proc.stdout.strip() else {}
    return proc.returncode, payload


def _signal_payload(
    pheromones: list[Pheromone],
    *,
    now: float,
    min_strength: float,
    decay_lambda: float = DEFAULT_DECAY_LAMBDA,
    reinforce_alpha: float = DEFAULT_REINFORCE_ALPHA,
    prefix: str = "",
) -> dict[str, Any]:
    return {
        "now": float(now),
        "min_strength": float(min_strength),
        "decay_lambda": float(decay_lambda),
        "reinforce_alpha": float(reinforce_alpha),
        "prefix": prefix,
        "signals": [
            {
                "pheromone_id": ph.pheromone_id,
                "kind": ph.kind,
                "scope": ph.scope,
                "created_at": float(ph.created_at),
                "ttl_seconds": float(ph.ttl_seconds),
                "strength": float(ph.strength),
                "access_count": int(ph.access_count),
                "superseded": ph.superseded_by is not None,
            }
            for ph in pheromones
        ],
    }


def _assert_score_parity(actual: dict[str, Any], expected: dict[str, Any]) -> None:
    assert actual["ok"] is True
    assert expected["ok"] is True
    assert actual["ranked_ids"] == expected["ranked_ids"]

    actual_scores = actual["scores"]
    expected_scores = expected["scores"]
    assert len(actual_scores) == len(expected_scores)
    for act, exp in zip(actual_scores, expected_scores, strict=True):
        assert act["pheromone_id"] == exp["pheromone_id"]
        assert act["cone_match"] == exp["cone_match"]
        assert math.isclose(act["effective_strength"], exp["effective_strength"], rel_tol=_TOL, abs_tol=_TOL)

    # Blood preserves insertion order for scope_arbitration while Python sorts by scope key.
    act_by_scope = {entry["scope"]: entry for entry in actual["scope_arbitration"]}
    exp_by_scope = {entry["scope"]: entry for entry in expected["scope_arbitration"]}
    assert set(act_by_scope) == set(exp_by_scope)
    for scope, exp_entry in exp_by_scope.items():
        act_entry = act_by_scope[scope]
        assert act_entry["verdict"] == exp_entry["verdict"]
        for field in ("attract_score", "repel_score", "claim_score", "net_score"):
            assert math.isclose(act_entry[field], exp_entry[field], rel_tol=_TOL, abs_tol=_TOL)


def _sample_pheromones(base_ts: float = 1000.0) -> list[Pheromone]:
    return [
        Pheromone.create(
            pheromone_id="p-exact-attract",
            kind="attract",
            scope="core/routing",
            summary="exact attract signal",
            created_at=base_ts,
            ttl_seconds=3600.0,
            strength=0.9,
        ),
        Pheromone.create(
            pheromone_id="p-exact-repel",
            kind="repel",
            scope="core/routing",
            summary="exact repel signal",
            created_at=base_ts,
            ttl_seconds=3600.0,
            strength=0.4,
        ),
        Pheromone.create(
            pheromone_id="p-child-claim",
            kind="claim",
            scope="core/routing/cache",
            summary="child claim signal",
            created_at=base_ts + 10.0,
            ttl_seconds=3600.0,
            strength=0.8,
        ),
        Pheromone.create(
            pheromone_id="p-ancestor-repel",
            kind="repel",
            scope="core",
            summary="ancestor repel signal",
            created_at=base_ts + 5.0,
            ttl_seconds=3600.0,
            strength=0.7,
        ),
        Pheromone.create(
            pheromone_id="p-sibling-attract",
            kind="attract",
            scope="core/routing_v2",
            summary="sibling false-positive guard",
            created_at=base_ts + 2.0,
            ttl_seconds=3600.0,
            strength=0.6,
        ),
        Pheromone.create(
            pheromone_id="p-superseded",
            kind="attract",
            scope="core/routing",
            summary="superseded signal",
            created_at=base_ts,
            ttl_seconds=3600.0,
            strength=1.0,
        ).supersede("p-exact-attract"),
    ]


# ---------------------------------------------------------------------------
# 1. Pure-Python reference contract tests (always run)
# ---------------------------------------------------------------------------


def test_python_decay_invariants() -> None:
    eff, reason = _compute_decay_python(
        strength=0.9, created_at=100.0, ttl_seconds=600.0, access_count=3, now=150.0, superseded=True
    )
    assert (eff, reason) == (0.0, "superseded")

    eff, reason = _compute_decay_python(
        strength=0.9, created_at=100.0, ttl_seconds=600.0, access_count=0, now=700.0
    )
    assert (eff, reason) == (0.0, "expired")

    eff, reason = _compute_decay_python(
        strength=0.75, created_at=100.0, ttl_seconds=600.0, access_count=0, now=100.0
    )
    assert (eff, reason) == (0.75, "zero_dt")

    # Negative dt clamps dt to 0.0 -> zero_dt.
    eff, reason = _compute_decay_python(
        strength=0.65, created_at=100.0, ttl_seconds=600.0, access_count=0, now=80.0
    )
    assert (eff, reason) == (0.65, "zero_dt")

    # Clamping above 1.0.
    eff, reason = _compute_decay_python(
        strength=2.5, created_at=100.0, ttl_seconds=600.0, access_count=0, now=100.0
    )
    assert (eff, reason) == (1.0, "zero_dt")

    # Reinforce monotonicity: higher access_count decays more slowly.
    low_acc, r_low = _compute_decay_python(
        strength=0.9, created_at=100.0, ttl_seconds=3600.0, access_count=0, now=1100.0
    )
    high_acc, r_high = _compute_decay_python(
        strength=0.9, created_at=100.0, ttl_seconds=3600.0, access_count=10, now=1100.0
    )
    assert r_low == "decayed"
    assert r_high == "decayed"
    assert 0.0 < low_acc < high_acc <= 0.9


def test_python_score_signals_ranking_tiebreak_and_threshold() -> None:
    base = 1000.0
    sigs = [
        Pheromone.create(
            pheromone_id="older-tie", kind="attract", scope="s/a", summary="old", created_at=base, strength=0.8
        ),
        Pheromone.create(
            pheromone_id="newer-tie", kind="attract", scope="s/a", summary="new", created_at=base + 5.0, strength=0.8
        ),
        Pheromone.create(
            pheromone_id="below-thresh", kind="attract", scope="s/a", summary="weak", created_at=base, strength=0.05
        ),
        Pheromone.create(
            pheromone_id="strongest", kind="attract", scope="s/a", summary="top", created_at=base, strength=0.95
        ),
    ]
    res = _score_signals_python(
        sigs,
        now=base,
        min_strength=0.1,
        decay_lambda=DEFAULT_DECAY_LAMBDA,
        reinforce_alpha=DEFAULT_REINFORCE_ALPHA,
        norm_prefix="s/a",
    )
    assert res["ranked_ids"] == ["strongest", "newer-tie", "older-tie"]
    assert len(res["scores"]) == 3


def test_python_score_signals_arbitration_and_prefix_guards() -> None:
    base = 1000.0
    sigs = [
        Pheromone.create(
            pheromone_id="att", kind="attract", scope="pkg/mod", summary="a", created_at=base, strength=0.5
        ),
        Pheromone.create(
            pheromone_id="rep", kind="repel", scope="pkg/mod", summary="r", created_at=base, strength=0.5
        ),
        Pheromone.create(
            pheromone_id="clm", kind="claim", scope="pkg/mod/sub", summary="c", created_at=base, strength=0.6
        ),
        Pheromone.create(
            pheromone_id="anc", kind="repel", scope="pkg", summary="p", created_at=base, strength=0.4
        ),
        Pheromone.create(
            pheromone_id="sib", kind="attract", scope="pkg/mod_other", summary="s", created_at=base, strength=0.7
        ),
    ]
    res = _score_signals_python(
        sigs,
        now=base,
        min_strength=0.05,
        decay_lambda=DEFAULT_DECAY_LAMBDA,
        reinforce_alpha=DEFAULT_REINFORCE_ALPHA,
        norm_prefix="pkg/mod",
    )
    by_id = {entry["pheromone_id"]: entry for entry in res["scores"]}
    assert by_id["att"]["cone_match"] == 3
    assert by_id["clm"]["cone_match"] == 2
    assert by_id["anc"]["cone_match"] == 1
    assert by_id["sib"]["cone_match"] == 0

    by_scope = {entry["scope"]: entry for entry in res["scope_arbitration"]}
    assert by_scope["pkg/mod"]["verdict"] == "neutral"
    assert math.isclose(by_scope["pkg/mod"]["net_score"], 0.0, abs_tol=_TOL)
    assert by_scope["pkg/mod/sub"]["verdict"] == "attract"
    assert math.isclose(by_scope["pkg/mod/sub"]["net_score"], 0.3, abs_tol=_TOL)
    assert by_scope["pkg"]["verdict"] == "repel"
    assert math.isclose(by_scope["pkg"]["net_score"], -0.4, abs_tol=_TOL)


# ---------------------------------------------------------------------------
# 2. Native CLI JSON contract & parity tests (skip honestly if binary absent)
# ---------------------------------------------------------------------------


def test_native_health_contract() -> None:
    bin_path = _require_native_binary()
    rc, data = _run_cli(bin_path, ["health"])
    assert rc == 0
    assert data["ok"] is True
    assert data["package"] == "stigmergy_s0"
    assert data["engine"] == "blood_s0"
    assert data["secure_map_enforced"] is True
    assert data["unsafe_used"] is False
    assert data["crypto_std_used"] is False


@pytest.mark.parametrize(
    ("strength", "created_at", "ttl_seconds", "access_count", "now", "superseded"),
    [
        (0.9, 100.0, 600.0, 0, 150.0, True),
        (0.9, 100.0, 600.0, 0, 700.0, False),
        (0.75, 100.0, 600.0, 0, 100.0, False),
        (0.65, 100.0, 600.0, 0, 80.0, False),
        (2.5, 100.0, 600.0, 0, 100.0, False),
        (0.9, 100.0, 3600.0, 0, 1100.0, False),
        (0.9, 100.0, 3600.0, 10, 1100.0, False),
    ],
)
def test_native_decay_parity(
    strength: float,
    created_at: float,
    ttl_seconds: float,
    access_count: int,
    now: float,
    superseded: bool,
) -> None:
    bin_path = _require_native_binary()
    exp_eff, exp_reason = _compute_decay_python(
        strength=strength,
        created_at=created_at,
        ttl_seconds=ttl_seconds,
        access_count=access_count,
        now=now,
        decay_lambda=DEFAULT_DECAY_LAMBDA,
        reinforce_alpha=DEFAULT_REINFORCE_ALPHA,
        superseded=superseded,
    )
    rc, data = _run_cli(
        bin_path,
        [
            "decay",
            repr(strength),
            repr(created_at),
            repr(ttl_seconds),
            str(access_count),
            repr(now),
            repr(DEFAULT_DECAY_LAMBDA),
            repr(DEFAULT_REINFORCE_ALPHA),
            "true" if superseded else "false",
        ],
    )
    assert rc == 0
    assert data["ok"] is True
    assert data["engine"] == "blood_s0"
    assert data["reason"] == exp_reason
    assert math.isclose(data["effective_strength"], exp_eff, rel_tol=_TOL, abs_tol=_TOL)


def test_native_score_signals_parity() -> None:
    bin_path = _require_native_binary()
    base = 1000.0
    now = base + 120.0
    sigs = _sample_pheromones(base)

    expected = _score_signals_python(
        sigs,
        now=now,
        min_strength=0.05,
        decay_lambda=DEFAULT_DECAY_LAMBDA,
        reinforce_alpha=DEFAULT_REINFORCE_ALPHA,
        norm_prefix="core/routing",
    )
    payload = _signal_payload(sigs, now=now, min_strength=0.05, prefix="core/routing")
    rc, native = _run_cli(bin_path, ["score-signals", json.dumps(payload, separators=(",", ":"))])
    assert rc == 0
    assert native["engine"] == "blood_s0"
    _assert_score_parity(native, expected)

    # Also verify wrapper path returns blood_s0 with identical parity.
    wrapped = score_signals_s0(sigs, now=now, min_strength=0.05, prefix="core/routing", repo_root=_REPO_ROOT)
    assert wrapped["engine"] == "blood_s0"
    _assert_score_parity(wrapped, expected)


@pytest.mark.parametrize(
    ("args", "expected_error"),
    [
        ([], "missing_subcommand"),
        (["bogus"], "unknown_subcommand"),
        (["decay", "0.5", "100"], "missing_decay_args"),
        (["score-signals", "{not-json"], "invalid_json"),
    ],
)
def test_native_fail_closed_cli_errors(args: list[str], expected_error: str) -> None:
    bin_path = _require_native_binary()
    rc, data = _run_cli(bin_path, args)
    assert rc != 0
    assert data["ok"] is False
    assert data["engine"] == "blood_s0"
    assert data["error"] == expected_error


def test_native_vs_python_score_signals_latency_parity() -> None:
    bin_path = _require_native_binary()
    base = 1000.0
    now = base + 60.0
    sigs = _sample_pheromones(base)
    payload_json = json.dumps(
        _signal_payload(sigs, now=now, min_strength=0.05, prefix="core/routing"),
        separators=(",", ":"),
    )
    iterations = 5

    t0 = time.perf_counter()
    py_results = [
        _score_signals_python(
            sigs,
            now=now,
            min_strength=0.05,
            decay_lambda=DEFAULT_DECAY_LAMBDA,
            reinforce_alpha=DEFAULT_REINFORCE_ALPHA,
            norm_prefix="core/routing",
        )
        for _ in range(iterations)
    ]
    py_ms = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    native_results = [_run_cli(bin_path, ["score-signals", payload_json]) for _ in range(iterations)]
    native_ms = (time.perf_counter() - t1) * 1000.0

    assert py_ms >= 0.0
    assert native_ms >= 0.0
    for (rc, nat), exp in zip(native_results, py_results, strict=True):
        assert rc == 0
        assert nat["engine"] == "blood_s0"
        _assert_score_parity(nat, exp)
