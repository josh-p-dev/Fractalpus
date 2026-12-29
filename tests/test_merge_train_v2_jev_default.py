"""Behavioral tests for Gap #5: Hosted Jev diff-risk verification default in merge_train_v2."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.merge_train_v2 import (
    MergeTrainDaemonV2,
    MergeVerifyPipeline,
    PREligibilityResult,
)


def _sample_pr(pr_number: int = 4414, head_sha: str = "abc1234567890") -> PREligibilityResult:
    return PREligibilityResult(
        pr_number=pr_number,
        title="feat: enable hosted jev diff-risk verification",
        head_ref="feat/cure-gap5-merge-train-jev-default",
        head_sha=head_sha,
        eligible=True,
        reason="eligible",
        files=["fractalpus/autopilot/merge_train_v2.py"],
        ci_green=True,
    )


def _write_ops_config(repo_dir: Path, jev_enabled: bool) -> None:
    ops_dir = repo_dir / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"jev": {"enabled": jev_enabled}}, indent=2),
        encoding="utf-8",
    )


def test_auto_enables_hosted_jev_when_config_enabled_and_api_key_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_ops_config(tmp_path, jev_enabled=True)
    monkeypatch.setenv("JEV_API_KEY", "jev_test_key_123")

    seen_kwargs: list[dict[str, Any]] = []

    def fake_verifier(diff_text: str, *, use_jev: bool = False) -> dict[str, Any]:
        seen_kwargs.append({"diff_text": diff_text, "use_jev": use_jev})
        return {
            "approved": True,
            "outcome": "APPROVED",
            "vetoed_by": [],
            "quorum_reason": "unanimous",
            "verdicts": [
                {"aspect": "security", "passed": True, "score": 0.98, "backend": "jev_live"},
            ],
        }

    pipeline = MergeVerifyPipeline(
        tmp_path,
        enable_bon_mav=True,
        enable_phase4_gate=False,
        bon_mav_verifier=fake_verifier,
    )
    assert pipeline.bon_mav_use_jev is True

    result = pipeline.verify(_sample_pr(), diff_text="+x = 1\n")
    assert result.approved is True
    assert seen_kwargs == [{"diff_text": "+x = 1\n", "use_jev": True}]
    assert result.scorer_backend == "hosted_jev"
    assert result.jev_receipt_id is not None and result.jev_receipt_id.startswith("jev-mt-")
    assert result.jev_fallback_telemetry is None
    assert result.bon_mav_report is not None
    assert result.bon_mav_report["scorer_backend"] == "hosted_jev"
    assert result.bon_mav_report["jev_receipt_id"] == result.jev_receipt_id
    assert result.bon_mav_report["jev_fallback"] is False


def test_preserves_upstream_jev_receipt_id_when_provided(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_ops_config(tmp_path, jev_enabled=True)
    monkeypatch.setenv("JEV_API_KEY", "jev_test_key_123")

    def fake_verifier(diff_text: str, *, use_jev: bool = False) -> dict[str, Any]:
        return {
            "approved": True,
            "outcome": "APPROVED",
            "vetoed_by": [],
            "scorer_backend": "hosted_jev",
            "jev_receipt_id": "jev-upstream-receipt-999",
            "verdicts": [],
        }

    pipeline = MergeVerifyPipeline(
        tmp_path,
        enable_bon_mav=True,
        enable_phase4_gate=False,
        bon_mav_verifier=fake_verifier,
    )
    result = pipeline.verify(_sample_pr(), diff_text="+y = 2\n")
    assert result.approved is True
    assert result.scorer_backend == "hosted_jev"
    assert result.jev_receipt_id == "jev-upstream-receipt-999"


def test_unconfigured_api_key_emits_honest_fallback_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_ops_config(tmp_path, jev_enabled=True)
    monkeypatch.delenv("JEV_API_KEY", raising=False)

    seen_use_jev: list[bool] = []

    def fake_verifier(diff_text: str, *, use_jev: bool = False) -> dict[str, Any]:
        seen_use_jev.append(use_jev)
        return {
            "approved": True,
            "outcome": "APPROVED",
            "vetoed_by": [],
            "verdicts": [
                {"aspect": "security", "passed": True, "score": 0.9, "backend": "deterministic"},
            ],
        }

    pipeline = MergeVerifyPipeline(
        tmp_path,
        enable_bon_mav=True,
        enable_phase4_gate=False,
        bon_mav_verifier=fake_verifier,
    )
    assert pipeline.bon_mav_use_jev is False

    result = pipeline.verify(_sample_pr(), diff_text="+z = 3\n")
    assert result.approved is True
    assert seen_use_jev == [False]
    assert result.scorer_backend == "deterministic_fallback"
    assert result.jev_receipt_id is None
    assert result.jev_fallback_telemetry is not None
    assert result.jev_fallback_telemetry["jev_fallback"] is True
    assert result.jev_fallback_telemetry["reason"] == "jev_api_key_unconfigured"
    assert result.jev_fallback_telemetry["jev_api_key_present"] is False
    assert result.bon_mav_report is not None
    assert result.bon_mav_report["jev_fallback"] is True
    assert result.bon_mav_report["scorer_backend"] == "deterministic_fallback"


def test_jev_config_disabled_overrides_auto_enable_even_with_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_ops_config(tmp_path, jev_enabled=False)
    monkeypatch.setenv("JEV_API_KEY", "jev_test_key_123")

    pipeline = MergeVerifyPipeline(
        tmp_path,
        enable_bon_mav=True,
        enable_phase4_gate=False,
        bon_mav_verifier=lambda diff, use_jev=False: {
            "approved": True,
            "outcome": "APPROVED",
            "vetoed_by": [],
            "verdicts": [{"aspect": "security", "passed": True, "backend": "deterministic"}],
        },
    )
    assert pipeline.bon_mav_use_jev is False
    result = pipeline.verify(_sample_pr(), diff_text="+a = 1\n")
    assert result.scorer_backend == "deterministic_fallback"
    assert result.jev_fallback_telemetry is not None
    assert result.jev_fallback_telemetry["reason"] == "jev_config_disabled"


def test_explicit_true_and_false_overrides_honored_in_daemon_and_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_ops_config(tmp_path, jev_enabled=True)
    monkeypatch.setenv("JEV_API_KEY", "jev_test_key_123")

    daemon_auto = MergeTrainDaemonV2(tmp_path, enable_bon_mav=True, dry_run=True)
    assert daemon_auto.pipeline is not None
    assert daemon_auto.pipeline.bon_mav_use_jev is True

    daemon_off = MergeTrainDaemonV2(tmp_path, enable_bon_mav=True, bon_mav_use_jev=False, dry_run=True)
    assert daemon_off.pipeline is not None
    assert daemon_off.pipeline.bon_mav_use_jev is False

    monkeypatch.delenv("JEV_API_KEY", raising=False)
    daemon_force_on = MergeTrainDaemonV2(tmp_path, enable_bon_mav=True, bon_mav_use_jev=True, dry_run=True)
    assert daemon_force_on.pipeline is not None
    assert daemon_force_on.pipeline.bon_mav_use_jev is True
