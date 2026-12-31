"""Behavioral edge tests for comms coalescer and envelope fail-closed validation."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.comms.coalescer import (
    DigestCoalescer,
    _fallback_file_lock,
    _fallback_read_json_file,
)
from fractalpus.comms.envelope import (
    CommsEnvelopeV1,
    EnvelopeKind,
    _fallback_redact_secret_text,
    make_envelope,
    redact_payload,
)


def test_fallback_file_lock_rejects_invalid_timeouts(tmp_path: Path) -> None:
    lock_path = tmp_path / "test.lock"
    for bad in (0, -1, float("nan"), float("inf"), float("-inf"), True, False, "0.5"):
        with pytest.raises(ValueError), _fallback_file_lock(lock_path, timeout_s=bad):  # type: ignore[arg-type]
            pass


def test_fallback_file_lock_raises_timeout_on_contention(tmp_path: Path) -> None:
    lock_path = tmp_path / "held.lock"
    lock_path.write_text("999999\n", encoding="utf-8")
    with pytest.raises(TimeoutError), _fallback_file_lock(lock_path, timeout_s=0.05):
        pass


def test_fallback_read_json_file_distinguishes_missing_vs_corrupt(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    assert _fallback_read_json_file(missing, default={"ok": True}) == {"ok": True}

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ValueError):
        _fallback_read_json_file(corrupt, default={})


def test_coalescer_fails_closed_on_corrupt_or_malformed_state(tmp_path: Path) -> None:
    coalescer = DigestCoalescer(ops_dir=tmp_path, mirror_blackboard=False)
    coalescer.ops_dir.mkdir(parents=True, exist_ok=True)

    coalescer.state_path.write_text("{bad json", encoding="utf-8")
    with pytest.raises(ValueError):
        coalescer.pending()

    coalescer.state_path.write_text(json.dumps({"version": 99, "pending": [], "flushed_keys": []}), encoding="utf-8")
    with pytest.raises(ValueError):
        coalescer.pending()

    coalescer.state_path.write_text(json.dumps({"version": 1, "pending": ["not-a-dict"], "flushed_keys": []}), encoding="utf-8")
    with pytest.raises(ValueError):
        coalescer.pending()

    coalescer.state_path.write_text(json.dumps({"version": 1, "pending": [], "flushed_keys": [123]}), encoding="utf-8")
    with pytest.raises(ValueError):
        coalescer.pending()


def test_coalescer_append_rejects_non_bool_wave_complete_and_empty_idempotency_key(
    tmp_path: Path,
) -> None:
    coalescer = DigestCoalescer(ops_dir=tmp_path, mirror_blackboard=False)
    env = make_envelope(to="@l0", kind=EnvelopeKind.PROGRESS, message="tick")

    with pytest.raises(ValueError):
        coalescer.append(env, wave_complete="yes")  # type: ignore[arg-type]

    env.idempotency_key = "   "
    with pytest.raises(ValueError):
        coalescer.append(env)


def test_envelope_validate_rejects_bad_schema_and_field_types() -> None:
    env = make_envelope(to="@l0", kind=EnvelopeKind.PROGRESS, message="ok")

    env.schema_version = ""
    with pytest.raises(ValueError):
        env.validate()
    env.schema_version = "1.0"

    env.message = 123  # type: ignore[assignment]
    with pytest.raises(ValueError):
        env.validate()
    env.message = "ok"

    env.sender_cid = 42  # type: ignore[assignment]
    with pytest.raises(ValueError):
        env.validate()
    env.sender_cid = ""

    env.ttl_s = True  # type: ignore[assignment]
    with pytest.raises(ValueError):
        env.validate()


def test_envelope_rejects_non_finite_payload_floats() -> None:
    for bad in (float("nan"), float("inf"), float("-inf")):
        assert not math.isfinite(bad)
        with pytest.raises(ValueError):
            make_envelope(to="@l0", kind=EnvelopeKind.PROGRESS, payload={"nested": [{"val": bad}]})

    redacted = redact_payload({"llm_tokens_used": float("nan")})
    assert redacted["llm_tokens_used"] == "[REDACTED]"


def test_envelope_from_dict_rejects_non_dict_payload_and_non_str_message() -> None:
    with pytest.raises(ValueError):
        CommsEnvelopeV1.from_dict({"to": "@l0", "kind": "PROGRESS", "payload": ["bad"]})

    with pytest.raises(ValueError):
        CommsEnvelopeV1.from_dict({"to": "@l0", "kind": "PROGRESS", "message": 999})


def test_fallback_redact_secret_text_validates_max_len() -> None:
    for bad in (True, False, -1, 1.5, "10"):
        with pytest.raises(ValueError):
            _fallback_redact_secret_text("hello", max_len=bad)  # type: ignore[arg-type]
