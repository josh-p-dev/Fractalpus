"""Hardening tests for cross-project compounding ROI and ledger bridge integrity.

Issue #6238 (SB-3, Epic #6235).
Covers NaN/Inf rejection, negative savings drift prevention, Bucket-A path/secret
redaction & leak detection, malformed ledger input resilience, and exact
backward compatibility of ``summarize_capability_ledger()`` telemetry fields.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.cross_project_compounding import (
    REDACTED_PATH_PLACEHOLDER,
    REDACTED_SECRET_PLACEHOLDER,
    SMARTSCRIPT_V2_SCHEMA,
    TRANSFER_SCHEMA_VERSION,
    CompoundingError,
    SanitizationLeakError,
    canonical_json_bytes,
    compute_sha256_digest,
    detect_unsanitized_leaks,
    measure_compounding_delta,
    sanitize_pack_payload,
    verify_bundle_integrity,
)
from fractalpus.smartscripts.ledger_bridge import (
    SAVINGS_PRICING_BASIS,
    record_execution_outcome,
    summarize_capability_ledger,
)


def _dynamic_api_secret() -> str:
    return ("s" + "k" + "-") + ("proj-" + "A1b2C3d4E5f6G7h8I9j0K1l2")


def _dynamic_win_path() -> str:
    return "C:" + chr(92) + "Users" + chr(92) + "demo" + chr(92) + "secret.cfg"


def _dynamic_posix_path() -> str:
    sep = chr(47)
    return sep + "home" + sep + "demo" + sep + "workspace" + sep + "token.txt"


# ---------------------------------------------------------------------------
# 1. Cross-project compounding: NaN/Inf & negative savings drift
# ---------------------------------------------------------------------------


def test_canonical_json_bytes_rejects_nan_and_inf() -> None:
    with pytest.raises(ValueError):
        canonical_json_bytes({"score": float("nan")})
    with pytest.raises(ValueError):
        canonical_json_bytes({"score": float("inf")})
    with pytest.raises(ValueError):
        canonical_json_bytes({"score": float("-inf")})


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf"), True, "not-a-num"])
def test_measure_compounding_delta_rejects_non_finite_and_invalid_inputs(bad_val: Any) -> None:
    baseline = {"total_count": 2, "zero_dollar_hits": 0, "wall_ms": 1000.0, "tokens": 5000}
    execution = {"executed_count": 2, "zero_dollar_hits": 2, "total_wall_ms": 100.0, "total_tokens": 0}

    with pytest.raises(CompoundingError):
        measure_compounding_delta({**baseline, "wall_ms": bad_val}, execution)
    with pytest.raises(CompoundingError):
        measure_compounding_delta(baseline, {**execution, "total_wall_ms": bad_val})
    with pytest.raises(CompoundingError):
        measure_compounding_delta(baseline, execution, usd_per_1k_tokens=bad_val)


def test_measure_compounding_delta_prevents_negative_savings_drift() -> None:
    baseline = {"total_count": 2, "zero_dollar_hits": 0, "wall_ms": 100.0, "tokens": 50}
    execution = {"executed_count": 2, "zero_dollar_hits": 1, "total_wall_ms": 950.0, "total_tokens": 800}

    delta = measure_compounding_delta(baseline, execution)
    assert delta["wall_ms_saved"] == 0.0
    assert delta["tokens_saved"] == 0
    assert delta["cost_usd_saved"] == 0.0
    assert math.isfinite(delta["speedup_factor"])


def test_measure_compounding_delta_zero_wall_ms_is_finite_json_safe() -> None:
    baseline = {"total_count": 2, "zero_dollar_hits": 0, "wall_ms": 2400.0, "tokens": 5000}
    execution = {"executed_count": 2, "zero_dollar_hits": 2, "total_wall_ms": 0.0, "total_tokens": 0}

    delta = measure_compounding_delta(baseline, execution)
    assert math.isfinite(delta["speedup_factor"])
    assert delta["speedup_factor"] > 1.0
    # Must serialize cleanly under strict JSON (no Infinity/NaN).
    json.dumps(delta, allow_nan=False)


# ---------------------------------------------------------------------------
# 2. Cross-project compounding: Bucket-A redaction & leak rejection
# ---------------------------------------------------------------------------


def test_sanitize_and_detect_bucket_a_secrets_and_paths() -> None:
    secret = _dynamic_api_secret()
    win_path = _dynamic_win_path()
    posix_path = _dynamic_posix_path()

    dirty = {
        "schema_version": SMARTSCRIPT_V2_SCHEMA,
        "pack_id": "bucket_a_check",
        "metadata": {
            "api_key": secret,
            "win_file": win_path,
            "posix_file": posix_path,
        },
    }

    assert detect_unsanitized_leaks(dirty)

    sanitized, counters = sanitize_pack_payload(dirty)
    assert counters["secrets_redacted"] >= 1
    assert counters["paths_normalized"] >= 2
    assert detect_unsanitized_leaks(sanitized) == []
    serialized = json.dumps(sanitized)
    assert secret not in serialized
    assert win_path not in serialized
    assert posix_path not in serialized
    assert REDACTED_SECRET_PLACEHOLDER in serialized
    assert REDACTED_PATH_PLACEHOLDER in serialized

    # Verify a validly signed bundle containing a leak is still rejected strictly.
    entry = {"pack_id": "bucket_a_check", "pack": dirty, "sha256": compute_sha256_digest(dirty)}
    crafted = {
        "schema_version": TRANSFER_SCHEMA_VERSION,
        "source_label": "crafted",
        "pack_count": 1,
        "packs": [entry],
    }
    crafted["manifest_sha256"] = compute_sha256_digest(crafted)
    with pytest.raises(SanitizationLeakError):
        verify_bundle_integrity(crafted, check_sanitization=True, strict=True)


# ---------------------------------------------------------------------------
# 3. Ledger bridge: NaN/Inf/malformed input resilience & backward compat
# ---------------------------------------------------------------------------


def test_ledger_bridge_rejects_nan_inf_and_malformed_jsonl(tmp_path: Path) -> None:
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    receipts = tmp_path / ".ops" / "smartscripts" / "exec_receipts.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    receipts.parent.mkdir(parents=True, exist_ok=True)

    # Mix valid JSONL with corrupted lines, non-dict entries, NaN/Inf strings, and negative values.
    ledger.write_text(
        "\n".join(
            [
                "{broken json",
                "[]",
                json.dumps(
                    {
                        "event_id": "ev-1",
                        "execution_id": "ex-1",
                        "capability_id": "py-lint",
                        "state": "effective",
                        "provenance": "live",
                        "detail": {
                            "receipt_id": "rc-1",
                            "execution_mode": "live",
                            "latency_ms": "NaN",
                            "tokens_saved": -50,
                            "ms_saved": "inf",
                            "usd_saved": "-inf",
                            "cost_usd": "NaN",
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    receipts.write_text(
        "\n".join(
            [
                "not json at all",
                json.dumps(
                    {
                        "receipt_id": "rc-2",
                        "execution_id": "ex-2",
                        "skill_id": "py-test",
                        "success": True,
                        "execution_mode": "live",
                        "provenance": "live",
                        "latency_ms": "inf",
                        "baseline_latency_ms": "NaN",
                        "tokens_saved": -10,
                        "tokens_used": -5,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    summary = summarize_capability_ledger(tmp_path, ledger_path=ledger, receipts_path=receipts)
    # Must serialize strictly without NaN/Inf.
    json.dumps(summary, allow_nan=False)

    assert summary["savings"]["tokens_saved"] >= 0
    assert summary["savings"]["ms_saved"] >= 0.0
    assert summary["savings"]["usd_saved"] >= 0.0
    assert summary["telemetry"]["mean_latency_ms"] >= 0.0
    assert summary["telemetry"]["mean_token_cost_usd"] >= 0.0
    assert math.isfinite(summary["telemetry"]["effectiveness_rate"])


def test_ledger_bridge_backward_compat_telemetry_fields(tmp_path: Path) -> None:
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    receipts = tmp_path / ".ops" / "smartscripts" / "exec_receipts.jsonl"

    outcome = record_execution_outcome(
        tmp_path,
        {
            "receipt_id": "rc-ok-1",
            "execution_id": "ex-ok-1",
            "skill_id": "pulse",
            "success": True,
            "verified": True,
            "execution_mode": "live",
            "provenance": "live_execution",
            "latency_ms": 120.0,
            "baseline_latency_ms": 1120.0,
            "tokens_saved": 2000,
            "tokens_used": 0,
        },
        ledger_path=ledger,
    )
    assert outcome["emitted_states"] == ["invoked", "executed", "effective", "verified"]
    assert outcome["savings"]["tokens_saved"] == 2000
    assert outcome["savings"]["ms_saved"] == 1000.0
    assert outcome["savings"]["usd_saved"] == 0.006
    assert outcome["savings"]["pricing_basis"] == SAVINGS_PRICING_BASIS

    summary = summarize_capability_ledger(tmp_path, ledger_path=ledger, receipts_path=receipts)

    # Exact backward-compatible top-level and telemetry keys.
    assert set(summary.keys()) >= {"counts", "savings", "telemetry", "per_skill"}
    telemetry = summary["telemetry"]
    assert telemetry["effectiveness_rate"] == 1.0
    assert telemetry["mean_latency_ms"] == 120.0
    assert telemetry["mean_token_cost_usd"] == 0.0
    assert summary["counts"]["invoked"] == 1
    assert summary["counts"]["executed"] == 1
    assert summary["counts"]["effective"] == 1
    assert summary["savings"]["tokens_saved"] == 2000
    assert summary["savings"]["ms_saved"] == 1000.0
    assert summary["savings"]["usd_saved"] == 0.006
    assert summary["savings"]["effective_runs"] == 1
    assert summary["savings"]["pricing_basis"] == SAVINGS_PRICING_BASIS
