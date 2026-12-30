"""Parity and fail-closed fallback tests for native Blood memory-cone bridge."""

from __future__ import annotations

import math
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.memory import (
    FALLBACK_BACKEND,
    NATIVE_BACKEND,
    SCHEMA_VERSION,
    assemble_memory_cone,
    assemble_memory_cone_python,
    fnv1a_64_hex,
    resolve_memory_cone_native_bin,
)


def _sample_fixture() -> dict[str, Any]:
    now_ts = 1_000.0
    scars = [
        {
            "record_id": "scar-a",
            "summary": "Avoid mutating shared lock table during teardown.",
            "score": 0.9,
            "scope": "fractalpus/memory/native_cone_bridge.py",
            "trust_tier": "receipt_verified",
            "active": True,
            "status": "active",
        },
        {
            "record_id": "scar-b",
            "summary": "Tie-breaker scar with equal score.",
            "score": 0.9,
            "scope": "fractalpus/memory/__init__.py",
            "trust_tier": "receipt_verified",
        },
        {
            "record_id": "scar-unverified",
            "summary": "Unverified note must be excluded.",
            "score": 1.0,
            "scope": "fractalpus/memory/native_cone_bridge.py",
            "trust_tier": "unverified_note",
        },
        {
            "record_id": "scar-legacy-unverified",
            "summary": "Legacy unverified tier must be excluded.",
            "score": 1.0,
            "scope": "fractalpus/memory/native_cone_bridge.py",
            "trust_tier": "unverified",
        },
        {
            "record_id": "scar-inactive",
            "summary": "Inactive scar must be excluded.",
            "score": 0.99,
            "scope": "fractalpus/memory/native_cone_bridge.py",
            "active": False,
        },
        {
            "record_id": "scar-retired",
            "summary": "Retired scar must be excluded.",
            "score": 0.99,
            "scope": "fractalpus/memory/native_cone_bridge.py",
            "status": "retired",
        },
        {
            "record_id": "scar-outside",
            "summary": "Outside owned globs.",
            "score": 0.99,
            "scope": "other/module.py",
        },
    ]
    pheromones = [
        {
            "key": "ph-repel-1",
            "scope": "fractalpus/memory/native_cone_bridge.py",
            "kind": "repel",
            "summary": "Hot contention on cone bridge.",
            "strength": 1.0,
            "deposited_at": 990.0,
            "ttl_s": 60.0,
        },
        {
            "key": "ph-attract-1",
            "scope": "fractalpus/memory/native_cone_bridge.py",
            "kind": "attract",
            "summary": "Recent verified fix.",
            "strength": 2.0,
            "deposited_at": 995.0,
            "ttl_s": 60.0,
        },
        {
            "key": "ph-expired",
            "scope": "fractalpus/memory/native_cone_bridge.py",
            "kind": "repel",
            "summary": "Expired repel pheromone.",
            "strength": 5.0,
            "deposited_at": 900.0,
            "ttl_s": 30.0,
        },
        {
            "key": "ph-outside",
            "scope": "unrelated/file.py",
            "kind": "repel",
            "summary": "Unrelated scope.",
            "strength": 5.0,
            "deposited_at": 999.0,
        },
    ]
    return {
        "owned_globs": ["fractalpus/memory/**/*.py"],
        "scars": scars,
        "pheromones": pheromones,
        "now_ts": now_ts,
        "decay_rate": 0.05,
        "max_chars": 8192,
        "top_k": 5,
    }


def test_fnv1a_64_hex_known_vectors() -> None:
    assert fnv1a_64_hex("") == "cbf29ce484222325"
    assert fnv1a_64_hex("foobar") == "85944171f73967e8"
    assert len(fnv1a_64_hex("cone memory")) == 16


def test_python_reference_ranking_decay_and_filtering() -> None:
    fx = _sample_fixture()
    res = assemble_memory_cone_python(**fx)

    assert res["ok"] is True
    assert res["schema_version"] == SCHEMA_VERSION
    assert res["backend"] == FALLBACK_BACKEND
    assert res["used_native"] is False

    # Trust-tier, active, status, and glob filtering.
    assert [s["record_id"] for s in res["ranked_scars"]] == ["scar-a", "scar-b"]

    # Repel ranked before attract even when attract has higher effective strength; expired excluded.
    assert [p["key"] for p in res["ranked_pheromones"]] == ["ph-repel-1", "ph-attract-1"]
    repel_eff = round(1.0 * math.exp(-0.05 * 10.0), 6)
    attract_eff = round(2.0 * math.exp(-0.05 * 5.0), 6)
    assert res["ranked_pheromones"][0]["effective_strength"] == repel_eff
    assert res["ranked_pheromones"][1]["effective_strength"] == attract_eff

    block = res["block"]
    lines = block.splitlines()
    assert lines[0] == "[Cone Memory & Pheromones]"
    assert lines[1].startswith("[repel:")
    assert lines[2].startswith("[scar:scar-a]")
    assert lines[3].startswith("[scar:scar-b]")
    assert lines[4].startswith("[attract:")
    assert res["memory_cone_digest"] == fnv1a_64_hex(block)


def test_no_799_byte_cap_and_clean_word_truncation() -> None:
    long_summary = " ".join(["word"] * 300)  # 1499 chars
    res = assemble_memory_cone_python(
        owned_globs=[],
        scars=[{"record_id": "s1", "summary": long_summary, "score": 1.0}],
        pheromones=[],
        now_ts=100.0,
        max_chars=8192,
    )
    assert len(res["block"]) > 799
    assert not res["block"].endswith("...")

    trunc = assemble_memory_cone_python(
        owned_globs=[],
        scars=[{"record_id": "s1", "summary": long_summary, "score": 1.0}],
        pheromones=[],
        now_ts=100.0,
        max_chars=120,
    )
    assert len(trunc["block"]) <= 120
    assert trunc["block"].endswith("...")
    assert trunc["memory_cone_digest"] == fnv1a_64_hex(trunc["block"])


def test_fallback_on_prefer_native_false() -> None:
    fx = _sample_fixture()
    res = assemble_memory_cone(**fx, prefer_native=False)
    assert res["used_native"] is False
    assert res["backend"] == FALLBACK_BACKEND
    assert res["fallback_reason"] == "prefer_native_disabled"
    assert res["native_elapsed_ms"] is None
    assert res["memory_cone_digest"] == fnv1a_64_hex(res["block"])


def test_fallback_on_missing_binary(tmp_path: Path) -> None:
    fx = _sample_fixture()
    missing = tmp_path / "does_not_exist.exe"
    assert resolve_memory_cone_native_bin(native_bin=missing) is None
    res = assemble_memory_cone(**fx, native_bin=missing)
    assert res["used_native"] is False
    assert res["backend"] == FALLBACK_BACKEND
    assert res["fallback_reason"] == "binary_not_found"
    assert res["native_elapsed_ms"] is None


def test_fallback_on_corrupt_malformed_json_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = tmp_path / "corrupt_memory_cone.exe"
    fake_bin.write_bytes(b"not-a-real-binary")

    def _fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout="{malformed json",
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)
    fx = _sample_fixture()
    res = assemble_memory_cone(**fx, native_bin=fake_bin)
    assert res["used_native"] is False
    assert res["backend"] == FALLBACK_BACKEND
    assert res["fallback_reason"] == "malformed_json"
    assert res["binary_sha256"] is not None


def test_native_python_parity_and_p95_latency() -> None:
    native_bin = resolve_memory_cone_native_bin()
    if native_bin is None:
        pytest.skip("native memory_cone binary not built in worktree")

    fx = _sample_fixture()
    py_res = assemble_memory_cone_python(**fx)

    elapsed_samples: list[float] = []
    nat_res: dict[str, Any] | None = None
    for _ in range(20):
        nat_res = assemble_memory_cone(**fx, native_bin=native_bin)
        assert nat_res["used_native"] is True
        assert nat_res["backend"] == NATIVE_BACKEND
        assert nat_res["fallback_reason"] is None
        assert isinstance(nat_res["native_elapsed_ms"], float)
        elapsed_samples.append(nat_res["native_elapsed_ms"])

    assert nat_res is not None
    assert nat_res["block"] == py_res["block"]
    assert nat_res["memory_cone_digest"] == py_res["memory_cone_digest"]
    assert nat_res["ranked_scars"] == py_res["ranked_scars"]
    assert nat_res["ranked_pheromones"] == py_res["ranked_pheromones"]

    elapsed_samples.sort()
    p95_idx = math.ceil(0.95 * len(elapsed_samples)) - 1
    p95_ms = elapsed_samples[max(0, min(p95_idx, len(elapsed_samples) - 1))]
    assert p95_ms < 5.0, f"expected p95 native_elapsed_ms < 5.0, got {p95_ms:.3f}"


def test_memory_cone_injector_wires_native_cone_bridge_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify memory_cone_injector delegates to native_cone_bridge and fails closed."""
    from fractalpus.memory_cone_injector import inject_cone_memory

    ops_dir = tmp_path / ".ops"
    ph_dir = ops_dir / "pheromones"
    ph_dir.mkdir(parents=True)
    (ph_dir / "test.pheromones.json").write_text(
        '{"entries":[{"key":"fractalpus/memory/native_cone_bridge.py","kind":"repel",'
        '"strength":1.0,"deposited_at":1000.0,"reason":"hot lock"}]}',
        encoding="utf-8",
    )

    fake_bin = tmp_path / "memory_cone.exe"
    fake_bin.write_bytes(b"fake")
    monkeypatch.setenv("FRACTALPUS_MEMORY_CONE_BIN", str(fake_bin))

    def _fake_ok_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=(
                '{"ok":true,"schema_version":"1.0","backend":"native_blood_s0",'
                '"native_elapsed_ms":0.25,'
                '"block":"[Cone Memory & Pheromones]\\n[repel:fractalpus/memory/native_cone_bridge.py] hot lock",'
                '"memory_cone_digest":"0123456789abcdef",'
                '"ranked_scars":[],"ranked_pheromones":[]}'
            ),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", _fake_ok_run)
    res_native = inject_cone_memory(
        tmp_path,
        owned_globs=["fractalpus/memory/**/*.py"],
        as_of=1001.0,
        ops_dir=ops_dir,
        record_ledger=False,
    )
    assert res_native.native_used is True
    assert res_native.engine == NATIVE_BACKEND
    assert "[repel:fractalpus/memory/native_cone_bridge.py] hot lock" in res_native.block

    # Corrupt output must fail closed to Python renderer with identical content.
    def _fake_bad_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=args[0], returncode=0, stdout="not-json", stderr=""
        )

    monkeypatch.setattr(subprocess, "run", _fake_bad_run)
    res_fb = inject_cone_memory(
        tmp_path,
        owned_globs=["fractalpus/memory/**/*.py"],
        as_of=1001.0,
        ops_dir=ops_dir,
        record_ledger=False,
    )
    assert res_fb.native_used is False
    assert res_fb.engine == FALLBACK_BACKEND
    assert res_fb.fallback_reason == "malformed_json"
    assert "[repel:fractalpus/memory/native_cone_bridge.py] hot lock" in res_fb.block
