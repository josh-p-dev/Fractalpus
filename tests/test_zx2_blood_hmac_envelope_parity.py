"""Comprehensive behavioral, telemetry, and fail-closed parity tests for zx2.

Covers both Pure-Blood S0 bridges:
- ``fractalpus.rsi.native_receipt_hmac_bridge``
- ``fractalpus.bus_cells.native_envelope_lint_bridge``
"""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus_cells import native_envelope_lint_bridge as env_bridge
from fractalpus.rsi import native_receipt_hmac_bridge as hmac_bridge

_GENESIS = "0" * 64
_TELEMETRY_KEYS = (
    "engine",
    "backend",
    "used_native",
    "fallback_reason",
    "elapsed_ms",
    "parity_ok",
    "parity_mismatch",
)

_VALID_ENVELOPE: dict[str, Any] = {
    "id": "msg-zx2-001",
    "sender": "l2-coord",
    "recipient": "l3-verifier",
    "kind": "directive",
    "priority": "high",
    "timestamp": "2027-01-01T00:00:00Z",
    "body": "verify parity",
}

_VALID_CARD: dict[str, Any] = {
    "slot": "zx2-1",
    "cid": "cid-zx2-001",
    "level": "L3",
    "role": "verifier",
    "updated_utc": "2027-01-01T00:00:00Z",
}


def _node_hash(prev_hex: str, leaf_hex: str) -> str:
    return hashlib.sha256(
        b"\x01" + bytes.fromhex(prev_hex) + bytes.fromhex(leaf_hex)
    ).hexdigest()


def _build_chain(count: int, *, key: str = "") -> tuple[str, str]:
    prev = _GENESIS
    lines: list[str] = []
    for seq in range(count):
        leaf = hashlib.sha256(f"zx2-leaf-{seq}".encode()).hexdigest()
        entry = _node_hash(prev, leaf)
        row: dict[str, Any] = {
            "seq": seq,
            "prev_entry_hash": prev,
            "leaf_hash": leaf,
            "entry_hash": entry,
        }
        if key:
            row["hmac_sha256"] = hmac.new(
                key.encode("utf-8"),
                entry.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
        lines.append(json.dumps(row, separators=(",", ":")))
        prev = entry
    return "\n".join(lines) + "\n", prev


def _assert_telemetry(res: dict[str, Any], expected_engine: str) -> None:
    for key in _TELEMETRY_KEYS:
        assert key in res, f"missing telemetry field {key!r} in {res!r}"
    assert res["engine"] == expected_engine
    assert isinstance(res["backend"], str) and res["backend"]
    assert isinstance(res["used_native"], bool)
    assert isinstance(res["elapsed_ms"], (int, float))
    assert res["elapsed_ms"] >= 0.0
    if res["used_native"]:
        assert res["backend"] == "native_blood_s0"
    else:
        assert res["backend"] in {"python_fallback", "native_blood_s0_failed"}
        assert isinstance(res["fallback_reason"], str) and res["fallback_reason"]


def _make_fake_binary(tmp_path: Path, name: str = "fake_s0_bin") -> Path:
    path = tmp_path / name
    path.write_text("# placeholder\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. Digests & HMAC-SHA256
# ---------------------------------------------------------------------------


def test_digest_text_valid_and_distinct() -> None:
    empty = hmac_bridge.digest_text("", force_python=True)
    _assert_telemetry(empty, "receipt_hmac_s0")
    assert empty["ok"] is True
    assert empty["sha256"] == hashlib.sha256(b"").hexdigest()

    payload = "fractalpus-zx2-digest"
    res = hmac_bridge.digest_text(payload, force_python=True)
    _assert_telemetry(res, "receipt_hmac_s0")
    assert res["ok"] is True
    assert res["sha256"] == hashlib.sha256(payload.encode("utf-8")).hexdigest()
    assert res["sha256"] != empty["sha256"]


def test_hmac_sha256_text_valid_and_key_sensitive() -> None:
    msg = "The quick brown fox jumps over the lazy dog"
    res = hmac_bridge.hmac_sha256_text("key", msg, force_python=True)
    _assert_telemetry(res, "receipt_hmac_s0")
    assert res["ok"] is True
    assert (
        res["hmac_sha256"]
        == "f7bc83f430538424b13298e6aa6fb143ef4d59a14946175997479dbc2d1a3cd8"
    )

    other = hmac_bridge.hmac_sha256_text("other-key", msg, force_python=True)
    _assert_telemetry(other, "receipt_hmac_s0")
    assert other["ok"] is True
    assert other["hmac_sha256"] != res["hmac_sha256"]


# ---------------------------------------------------------------------------
# 2. Receipt chain verification
# ---------------------------------------------------------------------------


def test_verify_receipt_chain_valid_empty_unkeyed_keyed() -> None:
    empty = hmac_bridge.verify_receipt_chain("", force_python=True)
    _assert_telemetry(empty, "receipt_hmac_s0")
    assert empty["ok"] is True
    assert empty["valid"] is True
    assert empty["entry_count"] == 0
    assert empty["last_entry_hash"] == _GENESIS
    assert empty["failure_seq"] == -1

    unkeyed_jsonl, unkeyed_last = _build_chain(3)
    unkeyed = hmac_bridge.verify_receipt_chain(unkeyed_jsonl, force_python=True)
    _assert_telemetry(unkeyed, "receipt_hmac_s0")
    assert unkeyed["ok"] is True
    assert unkeyed["valid"] is True
    assert unkeyed["entry_count"] == 3
    assert unkeyed["last_entry_hash"] == unkeyed_last

    key = "zx2-chain-key"
    keyed_jsonl, keyed_last = _build_chain(2, key=key)
    keyed = hmac_bridge.verify_receipt_chain(keyed_jsonl, key=key, force_python=True)
    _assert_telemetry(keyed, "receipt_hmac_s0")
    assert keyed["ok"] is True
    assert keyed["valid"] is True
    assert keyed["entry_count"] == 2
    assert keyed["last_entry_hash"] == keyed_last


def test_verify_receipt_chain_failure_modes() -> None:
    leaf0 = hashlib.sha256(b"zx2-0").hexdigest()
    e0 = _node_hash(_GENESIS, leaf0)

    # Broken link
    broken = json.dumps(
        {
            "seq": 0,
            "prev_entry_hash": "a" * 64,
            "leaf_hash": leaf0,
            "entry_hash": e0,
        }
    )
    r_broken = hmac_bridge.verify_receipt_chain(broken, force_python=True)
    _assert_telemetry(r_broken, "receipt_hmac_s0")
    assert r_broken["ok"] is True
    assert r_broken["valid"] is False
    assert r_broken["error_code"] == "BROKEN_CHAIN_LINK"

    # Sequence mismatch
    seq_bad = json.dumps(
        {
            "seq": 5,
            "prev_entry_hash": _GENESIS,
            "leaf_hash": leaf0,
            "entry_hash": e0,
        }
    )
    r_seq = hmac_bridge.verify_receipt_chain(seq_bad, force_python=True)
    _assert_telemetry(r_seq, "receipt_hmac_s0")
    assert r_seq["ok"] is True
    assert r_seq["valid"] is False
    assert r_seq["error_code"] == "SEQ_MISMATCH"

    # Invalid hex
    hex_bad = json.dumps(
        {
            "seq": 0,
            "prev_entry_hash": _GENESIS,
            "leaf_hash": "not-hex",
            "entry_hash": e0,
        }
    )
    r_hex = hmac_bridge.verify_receipt_chain(hex_bad, force_python=True)
    _assert_telemetry(r_hex, "receipt_hmac_s0")
    assert r_hex["ok"] is True
    assert r_hex["valid"] is False
    assert r_hex["error_code"] == "INVALID_HEX"

    # Bad HMAC
    bad_hmac = json.dumps(
        {
            "seq": 0,
            "prev_entry_hash": _GENESIS,
            "leaf_hash": leaf0,
            "entry_hash": e0,
            "hmac_sha256": "b" * 64,
        }
    )
    r_hmac = hmac_bridge.verify_receipt_chain(bad_hmac, key="secret", force_python=True)
    _assert_telemetry(r_hmac, "receipt_hmac_s0")
    assert r_hmac["ok"] is True
    assert r_hmac["valid"] is False
    assert r_hmac["error_code"] == "HMAC_MISMATCH"


# ---------------------------------------------------------------------------
# 3. Bus envelopes, directory cards & self_test
# ---------------------------------------------------------------------------


def test_lint_envelope_valid_and_invalid() -> None:
    ok_res = env_bridge.lint_envelope(_VALID_ENVELOPE, prefer_native=False)
    _assert_telemetry(ok_res, "bus_envelope_lint_s0")
    assert ok_res["ok"] is True
    assert ok_res["valid"] is True
    assert ok_res["errors"] == []

    bad = {
        "id": "",
        "sender": "has space",
        "recipient": "has\ttab",
        "kind": "unknown_kind",
        "priority": "impossible",
        "timestamp": "bad-ts",
    }
    bad_res = env_bridge.lint_envelope(bad, prefer_native=False)
    _assert_telemetry(bad_res, "bus_envelope_lint_s0")
    assert bad_res["ok"] is True
    assert bad_res["valid"] is False
    assert set(bad_res["errors"]) == {
        "missing_field:id",
        "malformed_id:sender",
        "malformed_id:recipient",
        "invalid_kind:unknown_kind",
        "invalid_priority:impossible",
        "invalid_timestamp:bad-ts",
    }


def test_lint_directory_card_valid_and_invalid() -> None:
    ok_res = env_bridge.lint_directory_card(_VALID_CARD, prefer_native=False)
    _assert_telemetry(ok_res, "bus_envelope_lint_s0")
    assert ok_res["ok"] is True
    assert ok_res["valid"] is True
    assert ok_res["errors"] == []

    bad = {
        "slot": "",
        "cid": "bad cid",
        "level": "L99",
        "role": "",
        "updated_utc": "nope",
    }
    bad_res = env_bridge.lint_directory_card(bad, prefer_native=False)
    _assert_telemetry(bad_res, "bus_envelope_lint_s0")
    assert bad_res["ok"] is True
    assert bad_res["valid"] is False
    assert set(bad_res["errors"]) == {
        "missing_field:slot",
        "malformed_id:cid",
        "invalid_level:L99",
        "missing_field:role",
        "invalid_timestamp:nope",
    }


def test_envelope_bridge_self_test_telemetry() -> None:
    res = env_bridge.self_test(prefer_native=False)
    _assert_telemetry(res, "bus_envelope_lint_s0")
    assert res["ok"] is True
    assert res["version"] == "0.1.0"
    assert res["fallback_reason"] == "prefer_native_false"


# ---------------------------------------------------------------------------
# 4. Fail-closed parity mismatch detection
# ---------------------------------------------------------------------------


def test_hmac_bridge_parity_mismatch_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _make_fake_binary(tmp_path, "receipt_hmac_s0")

    monkeypatch.setattr(
        hmac_bridge,
        "_invoke_native",
        lambda _b, _p: ({"ok": True, "sha256": "0" * 64}, None),
    )
    d_res = hmac_bridge.digest_text("abc", binary_path=fake, verify_parity=True)
    _assert_telemetry(d_res, "receipt_hmac_s0")
    assert d_res["ok"] is False
    assert d_res["parity_ok"] is False
    assert d_res["error_code"] == "PARITY_MISMATCH"
    assert isinstance(d_res["parity_mismatch"], dict) and d_res["parity_mismatch"]

    monkeypatch.setattr(
        hmac_bridge,
        "_invoke_native",
        lambda _b, _p: ({"ok": True, "hmac_sha256": "f" * 64}, None),
    )
    h_res = hmac_bridge.hmac_sha256_text("k", "m", binary_path=fake, verify_parity=True)
    _assert_telemetry(h_res, "receipt_hmac_s0")
    assert h_res["ok"] is False
    assert h_res["parity_ok"] is False
    assert h_res["error_code"] == "PARITY_MISMATCH"
    assert isinstance(h_res["parity_mismatch"], dict) and h_res["parity_mismatch"]

    monkeypatch.setattr(
        hmac_bridge,
        "_invoke_native",
        lambda _b, _p: (
            {
                "ok": True,
                "valid": False,
                "entry_count": 99,
                "last_entry_hash": "1" * 64,
                "failure_seq": 0,
                "error_code": "BROKEN_CHAIN_LINK",
            },
            None,
        ),
    )
    c_res = hmac_bridge.verify_receipt_chain("", binary_path=fake, verify_parity=True)
    _assert_telemetry(c_res, "receipt_hmac_s0")
    assert c_res["ok"] is False
    assert c_res["parity_ok"] is False
    assert c_res["error_code"] == "PARITY_MISMATCH"
    assert isinstance(c_res["parity_mismatch"], dict) and c_res["parity_mismatch"]


def test_envelope_bridge_parity_mismatch_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _make_fake_binary(tmp_path, "bus_envelope_lint_s0")
    monkeypatch.setattr(
        env_bridge,
        "_invoke_native",
        lambda _b, _p: ({"ok": True, "valid": False, "errors": ["synthetic_drift"]}, None),
    )

    e_res = env_bridge.lint_envelope(_VALID_ENVELOPE, binary_path=fake, verify_parity=True)
    _assert_telemetry(e_res, "bus_envelope_lint_s0")
    assert e_res["ok"] is False
    assert e_res["parity_ok"] is False
    assert e_res["error_code"] == "PARITY_MISMATCH"
    assert isinstance(e_res["parity_mismatch"], dict) and e_res["parity_mismatch"]

    c_res = env_bridge.lint_directory_card(_VALID_CARD, binary_path=fake, verify_parity=True)
    _assert_telemetry(c_res, "bus_envelope_lint_s0")
    assert c_res["ok"] is False
    assert c_res["parity_ok"] is False
    assert c_res["error_code"] == "PARITY_MISMATCH"
    assert isinstance(c_res["parity_mismatch"], dict) and c_res["parity_mismatch"]


# ---------------------------------------------------------------------------
# 5. Fail-closed native failure detection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "failure_return",
    [
        (None, "native_exec_error:OSError:boom"),
        (None, "native_invalid_json:Expecting value"),
        (None, "native_non_object_json"),
        ({"ok": True}, None),  # missing required fields
    ],
)
def test_hmac_bridge_native_failure_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure_return: tuple[dict[str, Any] | None, str | None],
) -> None:
    fake = _make_fake_binary(tmp_path, "receipt_hmac_s0")
    monkeypatch.setattr(hmac_bridge, "_invoke_native", lambda _b, _p: failure_return)

    res = hmac_bridge.digest_text("abc", binary_path=fake, fail_closed=True)
    _assert_telemetry(res, "receipt_hmac_s0")
    assert res["ok"] is False
    assert res["parity_ok"] is False
    assert res["backend"] == "native_blood_s0_failed"
    assert res["error_code"] == "NATIVE_FAILURE"
    assert isinstance(res["fallback_reason"], str) and res["fallback_reason"]


@pytest.mark.parametrize(
    "failure_return",
    [
        (None, "native_exec_error"),
        (None, "native_invalid_json"),
        (None, "native_non_object_json"),
        (None, "native_failed"),
    ],
)
def test_envelope_bridge_native_failure_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure_return: tuple[dict[str, Any] | None, str | None],
) -> None:
    fake = _make_fake_binary(tmp_path, "bus_envelope_lint_s0")
    monkeypatch.setattr(env_bridge, "_invoke_native", lambda _b, _p: failure_return)

    res = env_bridge.lint_envelope(_VALID_ENVELOPE, binary_path=fake, fail_closed=True)
    _assert_telemetry(res, "bus_envelope_lint_s0")
    assert res["ok"] is False
    assert res["parity_ok"] is False
    assert res["backend"] == "native_blood_s0_failed"
    assert res["error_code"] == "NATIVE_FAILURE"
    assert isinstance(res["fallback_reason"], str) and res["fallback_reason"]


# ---------------------------------------------------------------------------
# 6. Real native binary when available, or explicit honest fallback receipt
# ---------------------------------------------------------------------------


def test_real_native_or_honest_fallback_receipts() -> None:
    hmac_bin = hmac_bridge.resolve_receipt_hmac_s0_binary()
    d_res = hmac_bridge.digest_text("zx2-live", verify_parity=True)
    _assert_telemetry(d_res, "receipt_hmac_s0")
    assert d_res["ok"] is True
    assert d_res["sha256"] == hashlib.sha256(b"zx2-live").hexdigest()
    if hmac_bin is not None:
        assert d_res["used_native"] is True
        assert d_res["parity_ok"] is True
    else:
        assert d_res["used_native"] is False
        assert d_res["fallback_reason"] == "native_binary_not_found"

    env_bin = env_bridge.resolve_bus_envelope_lint_s0_binary()
    e_res = env_bridge.lint_envelope(_VALID_ENVELOPE, verify_parity=True)
    _assert_telemetry(e_res, "bus_envelope_lint_s0")
    assert e_res["ok"] is True
    assert e_res["valid"] is True
    if env_bin is not None:
        assert e_res["used_native"] is True
        assert e_res["parity_ok"] is True
    else:
        assert e_res["used_native"] is False
        assert e_res["fallback_reason"] == "binary_not_found"
