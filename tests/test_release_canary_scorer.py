"""Behavioral tests for RT-1 Post-Release Live Canary Scorer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.release_train.canary_scorer import (
    EVIDENCE_LIVE_VERIFIED,
    EVIDENCE_PARTIAL_SIGNALS,
    EVIDENCE_UNVERIFIED,
    VERDICT_DEGRADED,
    VERDICT_HEALTHY,
    VERDICT_ROLLBACK_ADVISED,
    collect_post_cut_canary_signals,
    score_release_canary,
)
from fractalpus.release_train.post_cut_hook import run_post_cut_verification


class _StubPostVerifier:
    """Minimal real-interface verifier for live-seam post_cut_hook tests."""

    def __init__(self, receipt: dict[str, Any]) -> None:
        self._receipt = receipt

    def verify_local_release(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return dict(self._receipt)


def test_healthy_full_live_signals() -> None:
    result = score_release_canary(
        {
            "cli_discovery_errors": 0,
            "native_self_test": {"ok": True, "failed_checks": []},
            "wire_mesh_breaker": "closed",
            "hook_protojson_latency_ms": 42.5,
            "wheel_sha_parity": True,
        },
        release_tag="v3.14.0",
    )
    payload = result.to_dict()
    assert payload["verdict"] == VERDICT_HEALTHY
    assert payload["score"] == 100.0
    assert payload["release_tag"] == "v3.14.0"
    assert payload["evidence_level"] == EVIDENCE_LIVE_VERIFIED
    assert payload["degraded_reasons"] == []
    assert payload["rollback_reasons"] == []
    assert payload["timestamp_utc"]


def test_degraded_half_open_breaker_and_elevated_latency() -> None:
    result = score_release_canary(
        {
            "cli_discovery_errors": ["cmd_a_import_warn"],
            "native_self_test": True,
            "wire_mesh_breaker": "half_open",
            "hook_protojson_latency_ms": 410.0,
            "wheel_sha_parity": True,
        },
        release_tag="v3.14.1",
        hook_latency_budget_ms=250.0,
    )
    assert result.verdict == VERDICT_DEGRADED
    assert result.rollback_reasons == []
    assert "wire_mesh_breaker_half_open" in result.degraded_reasons
    assert "cli_discovery_errors:1" in result.degraded_reasons
    assert any(r.startswith("hook_protojson_latency_elevated:") for r in result.degraded_reasons)
    assert 0.0 < result.score < 100.0
    assert result.evidence_level == EVIDENCE_LIVE_VERIFIED


def test_rollback_advised_on_open_breaker_sha_mismatch_and_failed_self_test() -> None:
    result = score_release_canary(
        {
            "cli_discovery_errors": 4,
            "native_self_test": {"ok": False, "failed_checks": ["hook_bridge", "daemon_ipc"]},
            "wire_mesh_breaker": {"state": "open"},
            "hook_protojson_latency_ms": 950.0,
            "wheel_sha_parity": False,
        },
        release_tag="v3.14.2",
        hook_latency_budget_ms=250.0,
    )
    assert result.verdict == VERDICT_ROLLBACK_ADVISED
    assert result.score == 0.0
    assert "wire_mesh_breaker_open" in result.rollback_reasons
    assert "wheel_sha_parity_mismatch" in result.rollback_reasons
    assert "cli_discovery_errors_critical:4" in result.rollback_reasons
    assert any(r.startswith("native_self_test_failed") for r in result.rollback_reasons)
    assert any(r.startswith("hook_protojson_latency_critical:") for r in result.rollback_reasons)


def test_unverified_and_partial_signals_honesty_ladder() -> None:
    empty_res = score_release_canary({}, release_tag="v3.14.3")
    assert empty_res.evidence_level == EVIDENCE_UNVERIFIED
    assert empty_res.verdict == VERDICT_DEGRADED
    assert empty_res.score == 0.0
    assert "no_canary_signals_observed" in empty_res.degraded_reasons

    partial_res = score_release_canary(
        {"wheel_sha_parity": True, "wire_mesh_breaker": "closed"},
        release_tag="v3.14.4",
    )
    assert partial_res.evidence_level == EVIDENCE_PARTIAL_SIGNALS
    assert partial_res.verdict == VERDICT_HEALTHY
    assert partial_res.score == 100.0


def test_collect_post_cut_canary_signals_merges_receipt_and_explicit() -> None:
    signals = collect_post_cut_canary_signals(
        receipt={"checksum_verified": True, "canary_ok": True},
        live_contract_canary={"ok": True, "elapsed_ms": 115.0},
        explicit_signals={"wire_mesh_breaker": "closed", "cli_discovery_errors": 0},
    )
    scored = score_release_canary(signals, release_tag="v3.14.5")
    assert scored.verdict == VERDICT_HEALTHY
    assert scored.evidence_level == EVIDENCE_LIVE_VERIFIED
    assert scored.score == 100.0


def test_post_cut_hook_persists_canary_score_in_receipt(tmp_path: Path) -> None:
    verifier = _StubPostVerifier(
        {
            "overall_ok": True,
            "checksum_verified": True,
            "venv_install_ok": True,
            "canary_ok": True,
        }
    )
    res = run_post_cut_verification(
        repo_root=tmp_path,
        release_tag="v3.14.6",
        local_wheel_path=tmp_path / "fractalpus-3.14.6-py3-none-any.whl",
        verifier=verifier,
        canary_signals={
            "cli_discovery_errors": 0,
            "wire_mesh_breaker": "closed",
            "hook_protojson_latency_ms": 88.0,
        },
    )

    assert res["ok"] is True
    assert isinstance(res.get("canary_score"), dict)
    assert res["canary_score"]["verdict"] == VERDICT_HEALTHY
    assert res["canary_score"]["evidence_level"] == EVIDENCE_LIVE_VERIFIED
    assert res["canary_score"]["score"] == 100.0

    receipt_path = Path(res["receipt_path"])
    assert receipt_path.is_file()
    persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert persisted["canary_score"] == res["canary_score"]
