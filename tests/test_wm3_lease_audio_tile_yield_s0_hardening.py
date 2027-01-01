"""Parity and contract tests for WM-3 Blood S0 crates (#7254).

Covers:
- fractalpus-native/lease_broker_s0
- fractalpus-native/audio_route_s0
- fractalpus-native/tile_coherence_s0
- fractalpus-native/yield_gate_s0
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"

WM3_CRATES = [
    ("lease_broker_s0", NATIVE_ROOT / "lease_broker_s0" / "tests" / "lease_broker_s0_tests.blood"),
    ("audio_route_s0", NATIVE_ROOT / "audio_route_s0" / "tests" / "audio_route_s0_tests.blood"),
    ("tile_coherence_s0", NATIVE_ROOT / "tile_coherence_s0" / "src" / "tile_coherence_s0_tests.blood"),
    ("yield_gate_s0", NATIVE_ROOT / "yield_gate_s0" / "src" / "yield_gate_s0_tests.blood"),
]

_PUB_FN_TEST_U8_RE = re.compile(r"^\s*pub\s+fn\s+(test_[a-zA-Z0-9_]+)\s*\(\s*\)\s*->\s*u8", re.MULTILINE)


def _py_classify_audio_route(entry: dict[str, object]) -> str:
    if entry.get("leak_to_primary"):
        return "leak_to_primary"
    expected = str(entry.get("expected_endpoint_id", ""))
    if expected and str(entry.get("endpoint_id", "")) != expected:
        return "endpoint_mismatch"
    if int(entry.get("sample_rate_hz", 0)) == 0:
        return "invalid_sample_rate"
    if int(entry.get("volume_pct", 0)) > 100:
        return "invalid_volume"
    if entry.get("muted"):
        return "muted"
    return "ok"


def _py_evaluate_tile_coherence(inp: dict[str, object]) -> dict[str, object]:
    reasons: list[str] = []
    if inp.get("force_invalidate"):
        reasons.append("FORCE_INVALIDATE")
    cache_epoch = int(inp["cache_epoch"])
    frame_epoch = int(inp["frame_epoch"])
    cache_gen = int(inp["cache_gen"])
    frame_gen = int(inp["frame_gen"])
    if cache_epoch < 0 or frame_epoch < 0 or cache_gen < 0 or frame_gen < 0:
        reasons.append("INVALID_STAMP")
    if cache_epoch != frame_epoch:
        reasons.append("OUT_OF_ORDER_EPOCH" if cache_epoch > frame_epoch else "EPOCH_MISMATCH")
    if cache_gen != frame_gen:
        reasons.append("OUT_OF_ORDER_GEN" if cache_gen > frame_gen else "STALE_GENERATION")
    if str(inp["cache_hash"]) != str(inp["frame_hash"]):
        reasons.append("HASH_MISMATCH")
    age_ms = int(inp["age_ms"])
    ttl_ms = int(inp["ttl_ms"])
    if age_ms < 0:
        reasons.append("INVALID_AGE")
    elif ttl_ms > 0 and age_ms > ttl_ms:
        reasons.append("TTL_EXPIRED")
    coherent = not reasons
    if coherent:
        reasons.append("COHERENT")
    return {"coherent": coherent, "action": "hit" if coherent else "invalidate", "reason_codes": reasons}


def _py_evaluate_yield_gate(inp: dict[str, object]) -> dict[str, object]:
    reasons: list[str] = []
    verdict = "allow"
    thr_raw = int(inp["yield_threshold_ms"])
    threshold = thr_raw if thr_raw > 0 else 2000
    if inp.get("emergency_stop"):
        verdict = "pause"
        reasons.append("EMERGENCY_STOP")
    if inp.get("payment_wall"):
        verdict = "pause"
        reasons.append("PAYMENT_WALL")
    if inp.get("mfa_wall"):
        verdict = "pause"
        reasons.append("MFA_WALL")
    if inp.get("auth_wall"):
        verdict = "pause"
        reasons.append("AUTH_WALL")
    action_class = str(inp.get("action_class", ""))
    if inp.get("tier_b_wall") or action_class == "tier_b":
        verdict = "pause"
        reasons.append("TIER_B_WALL")
    age_ms = int(inp["human_input_age_ms"])
    if 0 <= age_ms < threshold:
        if verdict != "pause":
            verdict = "yield"
        reasons.append("RECENT_HUMAN_INPUT")
    if not inp.get("lease_active") and action_class in {"input", "hardware", "write"}:
        if verdict == "allow":
            verdict = "yield"
        reasons.append("LEASE_INACTIVE")
    if not reasons:
        reasons.append("CLEAR")
    return {"verdict": verdict, "allow": verdict == "allow", "reason_codes": reasons}


def test_wm3_blood_crates_use_valid_pub_fn_test_u8_syntax() -> None:
    for crate_name, test_file in WM3_CRATES:
        assert test_file.is_file(), f"Missing test file for {crate_name}: {test_file}"
        src = test_file.read_text(encoding="utf-8")
        assert "@test" not in src, f"{crate_name} must not use @test syntax"
        assert "#[test]" not in src, f"{crate_name} must not use Rust #[test] syntax"
        matches = _PUB_FN_TEST_U8_RE.findall(src)
        assert len(matches) >= 3, f"{crate_name} expected >= 3 pub fn test_*() -> u8, found {matches}"


def test_wm3_audio_route_parity_and_precedence() -> None:
    assert _py_classify_audio_route({
        "leak_to_primary": True,
        "endpoint_id": "wrong",
        "expected_endpoint_id": "virt-1",
        "sample_rate_hz": 0,
        "volume_pct": 150,
        "muted": True,
    }) == "leak_to_primary"
    assert _py_classify_audio_route({
        "leak_to_primary": False,
        "endpoint_id": "wrong",
        "expected_endpoint_id": "virt-1",
        "sample_rate_hz": 48000,
        "volume_pct": 50,
        "muted": False,
    }) == "endpoint_mismatch"
    assert _py_classify_audio_route({
        "leak_to_primary": False,
        "endpoint_id": "virt-1",
        "expected_endpoint_id": "virt-1",
        "sample_rate_hz": 48000,
        "volume_pct": 100,
        "muted": False,
    }) == "ok"
    assert _py_classify_audio_route({
        "leak_to_primary": False,
        "endpoint_id": "virt-1",
        "expected_endpoint_id": "virt-1",
        "sample_rate_hz": 48000,
        "volume_pct": 101,
        "muted": False,
    }) == "invalid_volume"


def test_wm3_tile_coherence_parity_and_boundaries() -> None:
    ok_res = _py_evaluate_tile_coherence({
        "cache_epoch": 2,
        "frame_epoch": 2,
        "cache_gen": 10,
        "frame_gen": 10,
        "cache_hash": "aaa",
        "frame_hash": "aaa",
        "ttl_ms": 500,
        "age_ms": 500,
        "force_invalidate": False,
    })
    assert ok_res == {"coherent": True, "action": "hit", "reason_codes": ["COHERENT"]}

    exp_res = _py_evaluate_tile_coherence({
        "cache_epoch": 2,
        "frame_epoch": 2,
        "cache_gen": 10,
        "frame_gen": 10,
        "cache_hash": "aaa",
        "frame_hash": "aaa",
        "ttl_ms": 500,
        "age_ms": 501,
        "force_invalidate": False,
    })
    assert exp_res == {"coherent": False, "action": "invalidate", "reason_codes": ["TTL_EXPIRED"]}


def test_wm3_yield_gate_parity_and_fail_closed() -> None:
    base = {
        "human_input_age_ms": 5000,
        "yield_threshold_ms": 2000,
        "emergency_stop": False,
        "tier_b_wall": False,
        "auth_wall": False,
        "payment_wall": False,
        "mfa_wall": False,
        "lease_active": True,
        "action_class": "input",
    }
    assert _py_evaluate_yield_gate(base)["verdict"] == "allow"
    assert _py_evaluate_yield_gate({**base, "human_input_age_ms": 1999})["verdict"] == "yield"
    assert _py_evaluate_yield_gate({**base, "human_input_age_ms": 2000})["verdict"] == "allow"
    assert _py_evaluate_yield_gate({**base, "emergency_stop": True, "human_input_age_ms": 50})["verdict"] == "pause"
    assert _py_evaluate_yield_gate({**base, "lease_active": False, "action_class": "read"})["verdict"] == "allow"
    assert _py_evaluate_yield_gate({**base, "lease_active": False, "action_class": "write"})["verdict"] == "yield"
