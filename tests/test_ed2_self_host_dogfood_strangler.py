"""Strangler-Fig & Honesty Ladder tests for dogfood_receipt_evaluator (ED-2 #8728)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus import self_host_dogfood as shd
from fractalpus.vitals import dogfood_receipt_evaluator as dre


def _make_receipt(
    engine_id: str = "stage_a",
    *,
    status: str = "ok",
    unit_verified: bool = True,
    live_verified: bool = False,
    evidence_class: str = "live_local_os_or_fs",
    synthetic_smoke_ok: bool = True,
    artifacts: list[str] | None = None,
    measured_benefit: dict | None = None,
    modeled_benefit: dict | None = None,
) -> dre.EngineStageReceipt:
    return dre.EngineStageReceipt(
        engine_id=engine_id,
        stage_name=f"Stage {engine_id}",
        status=status,
        unit_verified=unit_verified,
        live_verified=live_verified,
        latency_ms=12.3456,
        artifacts=artifacts if artifacts is not None else [],
        measured_benefit=measured_benefit if measured_benefit is not None else {"ok": 1},
        modeled_benefit=modeled_benefit if modeled_benefit is not None else {"estimated_tokens_saved": 50},
        evidence_class=evidence_class,  # type: ignore[arg-type]
        synthetic_smoke_ok=synthetic_smoke_ok,
    )


def test_reexport_identity_and_backwards_compatibility() -> None:
    assert shd.SCHEMA_VERSION == dre.SCHEMA_VERSION
    assert shd.EVIDENCE_CLASSES == dre.EVIDENCE_CLASSES
    assert shd.NON_LIVE_EVIDENCE_CLASSES == dre.NON_LIVE_EVIDENCE_CLASSES
    assert shd.SYNTHETIC_THEATER_ERROR_CODE == dre.SYNTHETIC_THEATER_ERROR_CODE
    assert shd.SyntheticTheaterViolationError is dre.SyntheticTheaterViolationError
    assert shd.validate_stage_honesty is dre.validate_stage_honesty
    assert shd.EngineStageReceipt is dre.EngineStageReceipt
    assert shd.DogfoodCycleReport is dre.DogfoodCycleReport
    assert shd._ONBOARD_CONCURRENCY_KEYS == dre.ONBOARD_CONCURRENCY_KEYS
    assert shd._ONBOARD_GHOST_HANDS_KEYS == dre.ONBOARD_GHOST_HANDS_KEYS
    assert shd._ONBOARD_GITIGNORE_ENTRIES == dre.ONBOARD_GITIGNORE_ENTRIES


@pytest.mark.parametrize("bad_class", ["synthetic_smoke", "mock_only", "degraded"])
def test_honesty_ladder_blocks_live_verified_on_non_live_evidence(bad_class: str) -> None:
    with pytest.raises(dre.SyntheticTheaterViolationError, match=dre.SYNTHETIC_THEATER_ERROR_CODE):
        _make_receipt(live_verified=True, evidence_class=bad_class)


def test_invalid_evidence_class_raises_value_error() -> None:
    with pytest.raises(ValueError, match="Invalid evidence_class"):
        _make_receipt(evidence_class="not_a_real_class")


def test_mixed_live_and_non_live_stages_keep_unit_and_live_separate() -> None:
    live_stage = _make_receipt(
        "live_stage",
        unit_verified=True,
        live_verified=True,
        evidence_class="live_external_receipt",
    )
    smoke_stage = _make_receipt(
        "smoke_stage",
        unit_verified=True,
        live_verified=False,
        evidence_class="synthetic_smoke",
    )
    verdict = dre.evaluate_dogfood_receipts([live_stage, smoke_stage], live_mode=True)
    assert verdict["overall_status"] == "ok"
    assert verdict["unit_verified"] is True
    assert verdict["live_verified"] is False
    assert verdict["missing_receipts"] is False
    assert verdict["stages_ok"] == 2
    assert verdict["stages_total"] == 2


def test_empty_receipts_fail_closed() -> None:
    verdict = dre.evaluate_dogfood_receipts([], live_mode=True)
    assert verdict["overall_status"] == "error"
    assert verdict["unit_verified"] is False
    assert verdict["live_verified"] is False
    assert verdict["synthetic_smoke_ok"] is False
    assert verdict["missing_receipts"] is True
    assert verdict["stages_total"] == 0


def test_missing_declared_artifacts_fail_closed(tmp_path: Path) -> None:
    existing = tmp_path / "present.json"
    existing.write_text("{}", encoding="utf-8")
    missing = tmp_path / "absent.json"

    stage_ok = _make_receipt(
        "stage_ok",
        unit_verified=True,
        live_verified=True,
        evidence_class="live_local_os_or_fs",
        artifacts=[str(existing)],
    )
    stage_missing = _make_receipt(
        "stage_missing",
        unit_verified=True,
        live_verified=True,
        evidence_class="live_local_os_or_fs",
        artifacts=[str(missing)],
    )

    verdict = dre.evaluate_dogfood_receipts(
        [stage_ok, stage_missing],
        live_mode=True,
        require_artifacts=True,
    )
    assert verdict["overall_status"] == "degraded"
    assert verdict["unit_verified"] is False
    assert verdict["live_verified"] is False
    assert verdict["missing_artifacts"] == [
        {"engine_id": "stage_missing", "artifact": str(missing)}
    ]


def test_build_dogfood_cycle_report_schema_and_benefit_separation(tmp_path: Path) -> None:
    s1 = _make_receipt(
        "engine_1",
        live_verified=True,
        evidence_class="live_local_os_or_fs",
        measured_benefit={"checks_passed": 3},
        modeled_benefit={"estimated_tokens_saved": 120},
    )
    s2 = _make_receipt(
        "engine_2",
        live_verified=True,
        evidence_class="live_external_receipt",
        measured_benefit={"checks_passed": 5},
        modeled_benefit={"estimated_tokens_saved": 80},
    )
    report = dre.build_dogfood_cycle_report(
        repo_root=tmp_path / "repo",
        ops_dir=tmp_path / "ops",
        live_mode=True,
        stages=[s1, s2],
        rsi_empirical_summary={"status": "ok"},
        ts_utc="2027-01-01T00:00:00+00:00",
    )
    payload = report.to_dict()
    assert payload["schema_version"] == dre.SCHEMA_VERSION
    assert payload["overall_status"] == "ok"
    assert payload["unit_verified"] is True
    assert payload["live_verified"] is True
    assert payload["measured_benefit"]["stages_ok"] == 2
    assert payload["measured_benefit"]["stages_total"] == 2
    assert payload["measured_benefit"]["by_stage"]["engine_1"] == {"checks_passed": 3}
    assert payload["measured_benefit"]["rsi_empirical_checks"] == {"status": "ok"}
    assert payload["modeled_benefit"]["is_modeled"] is True
    assert payload["modeled_benefit"]["estimated_tokens_saved_total"] == 200
    assert json.loads(report.to_json()) == payload


def test_zero_circular_imports_in_clean_subprocess() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "import fractalpus.vitals.dogfood_receipt_evaluator as m; "
                "assert 'fractalpus.self_host_dogfood' not in sys.modules; "
                "assert m.SCHEMA_VERSION == '1.0'"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
