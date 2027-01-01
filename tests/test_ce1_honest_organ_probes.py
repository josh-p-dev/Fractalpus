"""Adversarial falsification tests for CE-1 honest organ probes and census root resolution."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.octopus_ledger import census
from fractalpus.organ_probes import specialization_overlays
from fractalpus.organ_probes._common import OrganProbeContext
from fractalpus.organ_probes.live_receipt_validator import validate_live_jsonl_receipt


def _make_ctx(repo_root: Path) -> OrganProbeContext:
    spec = {
        "id": "specialization_overlays",
        "name": "Emergent Specialization Overlays & Cracked Squads",
        "required": True,
        "optional_until_merged": False,
        "order": 40,
    }
    return OrganProbeContext(
        spec=spec,
        repo_root=repo_root,
        package_root=repo_root,
        shipped_cfg={},
        active_cfg={},
        init_res=None,
        has_prior_waves=False,
    )


def test_validate_live_jsonl_receipt_missing_and_empty(tmp_path: Path) -> None:
    missing = validate_live_jsonl_receipt(tmp_path / "missing.jsonl")
    assert missing["status"] == "unobserved"
    assert missing["live_verified"] is False

    empty_file = tmp_path / "empty.jsonl"
    empty_file.write_text("", encoding="utf-8")
    empty = validate_live_jsonl_receipt(empty_file)
    assert empty["status"] == "unobserved"
    assert empty["live_verified"] is False


def test_validate_live_jsonl_receipt_predicate_and_fields(tmp_path: Path) -> None:
    receipt = tmp_path / "shift.jsonl"
    rows = [
        {"overlay_id": "a", "overlay_applied": False, "causal_synergy_score": 0.0},
        {"overlay_id": "b", "overlay_applied": True, "causal_synergy_score": 0.5},
    ]
    receipt.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    unmatched = validate_live_jsonl_receipt(
        receipt,
        required_fields=("overlay_id",),
        predicate=lambda rec: float(rec.get("causal_synergy_score") or 0) > 1.0,
    )
    assert unmatched["status"] == "unobserved"
    assert unmatched["live_verified"] is False
    assert unmatched["valid_records"] == 2
    assert unmatched["matched_records"] == 0

    matched = validate_live_jsonl_receipt(
        receipt,
        required_fields=("overlay_id",),
        predicate=lambda rec: rec.get("overlay_applied") is True,
    )
    assert matched["status"] == "pass"
    assert matched["live_verified"] is True
    assert matched["matched_records"] == 1


def test_specialization_probe_active_json_without_shift_receipts_is_unobserved(
    tmp_path: Path,
) -> None:
    spec_dir = tmp_path / ".ops" / "specialization"
    spec_dir.mkdir(parents=True)
    (spec_dir / "active.json").write_text(
        json.dumps({"active_overlay": "python-debugger"}),
        encoding="utf-8",
    )

    result = specialization_overlays.audit_specialization_overlays(_make_ctx(tmp_path))
    l4 = result["levels"]["l4_ops_receipts"]
    assert l4["status"] == "unobserved"
    assert l4["evidence"]["live_verified"] is False
    assert l4["evidence"]["active_json_present"] is True


def test_specialization_probe_zero_synergy_jsonl_is_unobserved(tmp_path: Path) -> None:
    spec_dir = tmp_path / ".ops" / "specialization"
    spec_dir.mkdir(parents=True)
    (spec_dir / "active.json").write_text(
        json.dumps({"active_overlay": "python-debugger"}),
        encoding="utf-8",
    )
    (spec_dir / "shifts.jsonl").write_text(
        json.dumps({"causal_synergy_score": 0, "overlay_applied": False}) + "\n",
        encoding="utf-8",
    )

    result = specialization_overlays.audit_specialization_overlays(_make_ctx(tmp_path))
    l4 = result["levels"]["l4_ops_receipts"]
    assert l4["status"] == "unobserved"
    assert l4["evidence"]["live_verified"] is False


@pytest.mark.parametrize(
    "record",
    [
        {"causal_synergy_score": 0.42},
        {"overlay_applied": True},
    ],
)
def test_specialization_probe_valid_shift_receipt_passes(
    tmp_path: Path, record: dict[str, object]
) -> None:
    spec_dir = tmp_path / ".ops" / "specialization"
    spec_dir.mkdir(parents=True)
    (spec_dir / "shifts.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")

    result = specialization_overlays.audit_specialization_overlays(_make_ctx(tmp_path))
    l4 = result["levels"]["l4_ops_receipts"]
    assert l4["status"] == "pass"
    assert l4["evidence"]["live_verified"] is True


def test_census_resolve_repo_root_from_site_packages_uses_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_file = (
        tmp_path
        / "venv"
        / "Lib"
        / "site-packages"
        / "fractalpus"
        / "octopus_ledger"
        / "census.py"
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True)
    monkeypatch.delenv("FRACTALPUS_REPO_ROOT", raising=False)
    monkeypatch.setattr(census, "__file__", str(fake_file))
    monkeypatch.chdir(workspace)

    assert census.resolve_repo_root() == workspace.resolve()


def test_census_resolve_repo_root_fails_closed_when_cwd_in_site_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site_pkgs = tmp_path / "venv" / "Lib" / "site-packages"
    fake_file = site_pkgs / "fractalpus" / "octopus_ledger" / "census.py"
    site_pkgs.mkdir(parents=True)
    monkeypatch.delenv("FRACTALPUS_REPO_ROOT", raising=False)
    monkeypatch.setattr(census, "__file__", str(fake_file))
    monkeypatch.chdir(site_pkgs)

    with pytest.raises(ValueError, match="site-packages"):
        census.resolve_repo_root()


def test_census_resolve_repo_root_fails_closed_on_explicit_site_packages(
    tmp_path: Path,
) -> None:
    site_pkgs = tmp_path / "venv" / "Lib" / "site-packages" / "fractalpus"
    with pytest.raises(ValueError, match="site-packages"):
        census.resolve_repo_root(site_pkgs)
