"""Unit tests for #9727: rsi_living persisted_files write-order and pending tournament trigger."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fractalpus.autopilot.subsystems import rsi_living


def test_living_cycle_latest_records_persisted_files_truthfully(tmp_path: Path) -> None:
    """living_cycle_latest.json must list persisted files instead of []."""
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    receipt = rsi_living.run_rsi_living_tick(tmp_path, dry_run=False, live_triage=False)

    living_path = tmp_path / rsi_living.RSI_DIR_REL_PATH / rsi_living.LIVING_CYCLE_FILENAME
    assert living_path.is_file()
    persisted_receipt = json.loads(living_path.read_text(encoding="utf-8"))

    expected = {
        ".ops/rsi/compiled_guards_latest.json",
        ".ops/rsi/scars_triaged_latest.json",
        ".ops/rsi/wave_brief_latest.md",
        ".ops/rsi/living_cycle_latest.json",
    }
    assert set(receipt["persisted_files"]) == expected
    assert set(persisted_receipt["persisted_files"]) == expected
    assert persisted_receipt["persisted_files"] == receipt["persisted_files"]
    assert not (
        tmp_path / rsi_living.RSI_DIR_REL_PATH / rsi_living.PENDING_TOURNAMENT_FILENAME
    ).exists()


def test_pending_tournament_trigger_noop_when_no_actionable_scars(tmp_path: Path) -> None:
    """Empty/no-op tick must not emit borax_tournament_pending.json."""
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    receipt = rsi_living.run_rsi_living_tick(tmp_path, dry_run=False, live_triage=False)

    pending_path = tmp_path / rsi_living.RSI_DIR_REL_PATH / rsi_living.PENDING_TOURNAMENT_FILENAME
    assert not pending_path.exists()
    assert receipt["borax_tournament_trigger"]["status"] == "idle"
    assert receipt["borax_tournament_trigger"]["emitted"] is False


def test_pending_tournament_trigger_emitted_for_disjoint_actionable_scars(
    tmp_path: Path,
) -> None:
    """Actionable disjoint scars emit a bounded, schema-clean pending trigger file."""
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    fake_scars: list[dict[str, Any]] = [
        {"fingerprint": "scar-b", "target_globs": ["fractalpus/b.py"]},
        {"fingerprint": "scar-a", "target_globs": ["fractalpus/a.py"]},
        # Overlapping glob with scar-a should be excluded from the disjoint batch
        {"fingerprint": "scar-a-dup", "target_globs": ["fractalpus/a.py"]},
    ]
    with patch.object(rsi_living, "triage_scars", return_value=fake_scars):
        receipt = rsi_living.run_rsi_living_tick(tmp_path, dry_run=False, live_triage=False)

    pending_path = tmp_path / rsi_living.RSI_DIR_REL_PATH / rsi_living.PENDING_TOURNAMENT_FILENAME
    assert pending_path.is_file()
    pending_payload = json.loads(pending_path.read_text(encoding="utf-8"))

    assert pending_payload["schema_version"] == 1
    assert pending_payload["created_utc"].endswith("Z")
    assert pending_payload["reason"] == "actionable_disjoint_scars"
    assert pending_payload["scar_count"] == 2
    assert pending_payload["scar_fingerprints"] == ["scar-a", "scar-b"]
    assert pending_payload["touched_globs"] == ["fractalpus/a.py", "fractalpus/b.py"]
    assert receipt["borax_tournament_trigger"]["status"] == "emitted"
    assert receipt["borax_tournament_trigger"]["emitted"] is True

    # living_cycle_latest.json must include the newly emitted pending trigger file
    living_path = tmp_path / rsi_living.RSI_DIR_REL_PATH / rsi_living.LIVING_CYCLE_FILENAME
    persisted_receipt = json.loads(living_path.read_text(encoding="utf-8"))
    pending_rel = ".ops/rsi/borax_tournament_pending.json"
    assert pending_rel in persisted_receipt["persisted_files"]
    assert pending_rel in receipt["persisted_files"]


def test_pending_tournament_trigger_does_not_overwrite_existing(tmp_path: Path) -> None:
    """Existing unconsumed borax_tournament_pending.json must not be clobbered."""
    rsi_dir = tmp_path / rsi_living.RSI_DIR_REL_PATH
    rsi_dir.mkdir(parents=True, exist_ok=True)
    pending_path = rsi_dir / rsi_living.PENDING_TOURNAMENT_FILENAME
    original = {"schema_version": 1, "marker": "keep-me"}
    pending_path.write_text(json.dumps(original), encoding="utf-8")

    fake_scars: list[dict[str, Any]] = [
        {"fingerprint": "scar-z", "target_globs": ["fractalpus/z.py"]},
    ]
    with (
        patch.object(rsi_living, "triage_scars", return_value=fake_scars),
        patch.object(rsi_living, "run_borax_tournament", return_value={"status": "stub"}),
    ):
        receipt = rsi_living.run_rsi_living_tick(tmp_path, dry_run=False, live_triage=False)

    assert json.loads(pending_path.read_text(encoding="utf-8")) == original
    assert receipt["borax_tournament_trigger"]["status"] == "already_pending"
    assert receipt["borax_tournament_trigger"]["emitted"] is False
