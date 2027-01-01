"""Tests for AX-2 #8093: staleness config-hash and bidirectional zone recompute."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hooks import shift_staleness_guard as ssg


def _write_repo_config(repo_root: Path, shift_budgets: dict[str, Any]) -> None:
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    cfg = {"shift_budgets": shift_budgets}
    (ops_dir / "fractalpus.json").write_text(json.dumps(cfg), encoding="utf-8")


def _state_file(artifact_dir: Path) -> Path:
    return artifact_dir / "scratch" / ".fractalpus_shift_state.json"


def _make_payload(
    *,
    cid: str,
    cwd: Path,
    artifact_dir: Path,
    steps: int = 0,
    level: str = "L1",
) -> dict[str, Any]:
    return {
        "conversationId": cid,
        "cwd": str(cwd),
        "artifactDirectoryPath": str(artifact_dir),
        "initialNumSteps": steps,
        "roleLevel": level,
    }


def test_compute_thresholds_hash_deterministic_and_numeric_equivalence() -> None:
    t1 = {"yellow_steps": 500, "red_steps": 800, "yellow_transcript_mb": 2.0, "enabled": True}
    t2 = {"enabled": True, "red_steps": 800.0, "yellow_transcript_mb": 2, "yellow_steps": 500.0}
    t3 = {"yellow_steps": 500, "red_steps": 900, "yellow_transcript_mb": 2.0, "enabled": True}

    h1 = ssg._compute_thresholds_hash(t1)
    h2 = ssg._compute_thresholds_hash(t2)
    h3 = ssg._compute_thresholds_hash(t3)

    assert h1 == h2
    assert h1 != h3
    assert len(h1) == 64


def test_raising_thresholds_downgrades_red_to_green_and_updates_hash(tmp_path: Path) -> None:
    cid = "11111111-1111-1111-1111-111111111111"
    repo_root = tmp_path / "repo"
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir(parents=True, exist_ok=True)

    # Start with low thresholds so 250 steps latches RED.
    _write_repo_config(repo_root, {"yellow_steps": 100, "red_steps": 200})
    zone1, _ = ssg.get_live_staleness_status(
        _make_payload(cid=cid, cwd=repo_root, artifact_dir=artifact_dir, steps=250)
    )
    assert zone1 == "red"

    saved1 = json.loads(_state_file(artifact_dir).read_text(encoding="utf-8"))
    hash1 = saved1[cid]["shift_budgets_hash"]
    assert isinstance(hash1, str) and len(hash1) == 64

    # Raise thresholds well above 250 steps; zone must downgrade to GREEN.
    _write_repo_config(repo_root, {"yellow_steps": 500, "red_steps": 900})
    zone2, _ = ssg.get_live_staleness_status(
        _make_payload(cid=cid, cwd=repo_root, artifact_dir=artifact_dir, steps=250)
    )
    assert zone2 == "green"

    saved2 = json.loads(_state_file(artifact_dir).read_text(encoding="utf-8"))
    hash2 = saved2[cid]["shift_budgets_hash"]
    assert hash2 != hash1
    assert saved2[cid]["level"] == "green"
    assert saved2[cid]["last_zone"] == "green"


def test_lowering_thresholds_upgrades_green_to_yellow_or_red_from_max_steps(tmp_path: Path) -> None:
    cid = "22222222-2222-2222-2222-222222222222"
    repo_root = tmp_path / "repo"
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir(parents=True, exist_ok=True)

    # Start GREEN with 300 steps recorded in max_steps.
    _write_repo_config(repo_root, {"yellow_steps": 500, "red_steps": 900})
    zone1, _ = ssg.get_live_staleness_status(
        _make_payload(cid=cid, cwd=repo_root, artifact_dir=artifact_dir, steps=300)
    )
    assert zone1 == "green"

    # Lower yellow_steps below 300 while omitting steps in payload (recompute uses max_steps).
    _write_repo_config(repo_root, {"yellow_steps": 250, "red_steps": 600})
    zone2, _ = ssg.get_live_staleness_status(
        _make_payload(cid=cid, cwd=repo_root, artifact_dir=artifact_dir, steps=0)
    )
    assert zone2 == "yellow"

    # Lower red_steps below 300.
    _write_repo_config(repo_root, {"yellow_steps": 150, "red_steps": 250})
    zone3, _ = ssg.get_live_staleness_status(
        _make_payload(cid=cid, cwd=repo_root, artifact_dir=artifact_dir, steps=0)
    )
    assert zone3 == "red"


def test_unchanged_hash_preserves_monotonic_latching(tmp_path: Path) -> None:
    cid = "33333333-3333-3333-3333-333333333333"
    repo_root = tmp_path / "repo"
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir(parents=True, exist_ok=True)

    _write_repo_config(repo_root, {"yellow_steps": 100, "red_steps": 200})
    zone1, _ = ssg.get_live_staleness_status(
        _make_payload(cid=cid, cwd=repo_root, artifact_dir=artifact_dir, steps=250)
    )
    assert zone1 == "red"

    # Same thresholds, lower steps in payload -> remains latched RED.
    zone2, _ = ssg.get_live_staleness_status(
        _make_payload(cid=cid, cwd=repo_root, artifact_dir=artifact_dir, steps=10)
    )
    assert zone2 == "red"


def test_legacy_entry_without_hash_migrates_and_recomputes(tmp_path: Path) -> None:
    cid = "44444444-4444-4444-4444-444444444444"
    repo_root = tmp_path / "repo"
    artifact_dir = tmp_path / "artifacts"
    sf = _state_file(artifact_dir)
    sf.parent.mkdir(parents=True, exist_ok=True)

    # Legacy persisted entry missing shift_budgets_hash.
    legacy = {
        cid: {
            "level": "red",
            "last_zone": "red",
            "max_steps": 150,
            "compactions": 0,
            "last_reasons": ["legacy_red"],
        }
    }
    sf.write_text(json.dumps(legacy), encoding="utf-8")

    _write_repo_config(repo_root, {"yellow_steps": 500, "red_steps": 900})
    zone, _ = ssg.get_live_staleness_status(
        _make_payload(cid=cid, cwd=repo_root, artifact_dir=artifact_dir, steps=0)
    )
    assert zone == "green"

    migrated = json.loads(sf.read_text(encoding="utf-8"))
    assert "shift_budgets_hash" in migrated[cid]
    assert len(migrated[cid]["shift_budgets_hash"]) == 64
    assert migrated[cid]["level"] == "green"


def test_persisted_compactions_honored_on_recompute_without_transcript(tmp_path: Path) -> None:
    cid = "55555555-5555-5555-5555-555555555555"
    repo_root = tmp_path / "repo"
    artifact_dir = tmp_path / "artifacts"
    sf = _state_file(artifact_dir)
    sf.parent.mkdir(parents=True, exist_ok=True)

    # Persisted entry has compactions=2 and no transcript.
    persisted = {
        cid: {
            "level": "green",
            "last_zone": "green",
            "max_steps": 50,
            "compactions": 2,
        }
    }
    sf.write_text(json.dumps(persisted), encoding="utf-8")

    # Lower pcp_rotation_compactions to 2 for L1 tier -> must upgrade to RED.
    _write_repo_config(
        repo_root,
        {"yellow_steps": 500, "red_steps": 900, "pcp_rotation_compactions": 2},
    )
    zone, reasons = ssg.get_live_staleness_status(
        _make_payload(cid=cid, cwd=repo_root, artifact_dir=artifact_dir, steps=0, level="L1")
    )
    assert zone == "red"
    assert any("compactions=2" in r for r in reasons)
