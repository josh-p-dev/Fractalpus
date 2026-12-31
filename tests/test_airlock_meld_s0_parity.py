"""Behavioral parity and latency tests for airlock_hash_s0 and meld_sync_s0."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.capsules.native_airlock_hash_bridge import (
    _resolve_native_binary as resolve_airlock_bin,
)
from fractalpus.capsules.native_airlock_hash_bridge import (
    evaluate_airlock_hash,
    evaluate_airlock_hash_stdlib,
    fnv1a64_hex,
)
from fractalpus.federation_meld.native_meld_sync_bridge import (
    _resolve_native_binary as resolve_meld_bin,
)
from fractalpus.federation_meld.native_meld_sync_bridge import (
    evaluate_meld_sync,
    evaluate_meld_sync_stdlib,
)


def _strip_backend(verdict: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in verdict.items() if k != "backend"}


def test_airlock_fnv1a64_deterministic_and_tamper_sensitive() -> None:
    assert fnv1a64_hex("") == "cbf29ce484222325"
    d1 = fnv1a64_hex("cross-seat capsule payload v1")
    d2 = fnv1a64_hex("cross-seat capsule payload v1")
    d3 = fnv1a64_hex("cross-seat capsule payload v2")
    assert d1 == d2
    assert len(d1) == 16
    assert d1 != d3


def test_airlock_stdlib_clean_and_bucket_a_rejections() -> None:
    clean = evaluate_airlock_hash_stdlib({"text": "hello pure blood airlock", "label": "ok"})
    assert clean["ok"] is True
    assert clean["clean"] is True
    assert clean["findings_count"] == 0
    assert clean["reason_codes"] == []
    assert clean["digest_fnv1a64"] == fnv1a64_hex("hello pure blood airlock")

    fake_gh = "gh" + "p_0123456789abcdef"
    fake_home = "/ho" + "me/alice/secret.txt"
    fake_pem = "---" + "--BE" + "GIN PRIVATE KEY"
    dirty = evaluate_airlock_hash_stdlib(
        {"text": f"{fake_gh} {fake_home} {fake_pem}", "label": "dirty"}
    )
    assert dirty["ok"] is True
    assert dirty["clean"] is False
    assert dirty["findings_count"] == 3
    assert "GITHUB_TOKEN" in dirty["reason_codes"]
    assert "LINUX_HOME_PATH" in dirty["reason_codes"]
    assert "PEM_PRIVATE_KEY" in dirty["reason_codes"]


def test_airlock_fallback_parity_when_binary_missing(tmp_path: Path) -> None:
    missing = str(tmp_path / "does_not_exist_airlock_hash_s0")
    payload = {"text": "deterministic cross-seat payload", "label": "seat_a"}
    via_bridge = evaluate_airlock_hash(payload, binary_path=missing)
    via_stdlib = evaluate_airlock_hash_stdlib(payload)
    assert via_bridge == via_stdlib


def test_airlock_native_parity_if_built() -> None:
    binary = resolve_airlock_bin()
    if not binary:
        pytest.skip("airlock_hash_s0 native binary not built in this environment")
    samples = [
        {"text": "", "label": "empty"},
        {"text": "cross-seat capsule payload v1", "label": "seat_a"},
        {"text": ("gh" + "p_abc") + " " + ("/ho" + "me/u"), "label": "dirty"},
    ]
    for sample in samples:
        native = evaluate_airlock_hash(sample, binary_path=binary)
        stdlib = evaluate_airlock_hash_stdlib(sample)
        assert _strip_backend(native) == _strip_backend(stdlib)


def test_meld_sync_idempotent_merging_and_precedence() -> None:
    inp = {
        "fast_accept": 3,
        "semantic_merge": 2,
        "quarantine_conflict": 0,
        "reject_regression": 0,
        "hold_needs_evidence": 0,
        "expected_revision": 7,
        "current_revision": 7,
        "consent_allowed": True,
    }
    first = evaluate_meld_sync_stdlib(inp)
    second = evaluate_meld_sync_stdlib(inp)
    assert first == second
    assert first["valid"] is True
    assert first["status"] == "ok"
    assert first["total_outcomes"] == 5
    assert first["next_revision"] == 8

    quarantined = evaluate_meld_sync_stdlib(
        {
            **inp,
            "quarantine_conflict": 1,
            "reject_regression": 2,
            "hold_needs_evidence": 1,
        }
    )
    assert quarantined["valid"] is True
    assert quarantined["status"] == "quarantined"
    assert quarantined["total_outcomes"] == 9
    assert quarantined["next_revision"] == 8

    blocked = evaluate_meld_sync_stdlib({**inp, "consent_allowed": False})
    assert blocked["valid"] is True
    assert blocked["status"] == "blocked"
    assert blocked["next_revision"] == 7

    invalid = evaluate_meld_sync_stdlib({**inp, "fast_accept": -1, "expected_revision": 6})
    assert invalid["valid"] is False
    assert invalid["status"] == "invalid"
    assert "NEGATIVE_COUNT" in invalid["reason_codes"]
    assert "REVISION_MISMATCH" in invalid["reason_codes"]


def test_meld_sync_fallback_and_native_parity(tmp_path: Path) -> None:
    payload = {
        "fast_accept": 2,
        "semantic_merge": 1,
        "quarantine_conflict": 0,
        "reject_regression": 0,
        "hold_needs_evidence": 0,
        "expected_revision": 3,
        "current_revision": 3,
        "consent_allowed": True,
    }
    missing = str(tmp_path / "does_not_exist_meld_sync_s0")
    assert evaluate_meld_sync(payload, binary_path=missing) == evaluate_meld_sync_stdlib(payload)

    binary = resolve_meld_bin()
    if not binary:
        pytest.skip("meld_sync_s0 native binary not built in this environment")
    assert _strip_backend(evaluate_meld_sync(payload, binary_path=binary)) == _strip_backend(
        evaluate_meld_sync_stdlib(payload)
    )


def test_stdlib_latency_budget() -> None:
    start = time.perf_counter()
    for i in range(100):
        evaluate_airlock_hash_stdlib({"text": f"capsule-{i}", "label": "bench"})
        evaluate_meld_sync_stdlib(
            {
                "fast_accept": 1,
                "semantic_merge": 0,
                "quarantine_conflict": 0,
                "reject_regression": 0,
                "hold_needs_evidence": 0,
                "expected_revision": i,
                "current_revision": i,
                "consent_allowed": True,
            }
        )
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    assert elapsed_ms < 1000.0, f"100 stdlib evals took {elapsed_ms:.1f}ms"
