"""Fault-injection and resilience tests for benchmarks.rotation_resilience."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.rotation_resilience import (  # noqa: E402
    ROTATION_PHASES,
    RotationError,
    RotationJournal,
    atomic_write_json,
    compute_handoff_digest,
    validate_descendant_smokes,
    validate_handoff_payload,
    validate_successor_ack,
)


def _make_handoff(**overrides):
    payload = {
        "old_cid": "old-001",
        "new_cid": "new-002",
        "phase": "handoff_written",
        "adopted_descendants": ["child-1", "child-2"],
    }
    explicit_digest = overrides.pop("handoff_digest", None)
    payload.update(overrides)
    if explicit_digest is not None:
        payload["handoff_digest"] = explicit_digest
    else:
        payload["handoff_digest"] = compute_handoff_digest(payload)
    return payload


def _make_ack(**overrides):
    handoff = _make_handoff()
    ack = {
        "old_cid": handoff["old_cid"],
        "new_cid": handoff["new_cid"],
        "handoff_digest": handoff["handoff_digest"],
        "recorded_epoch": time.time(),
    }
    ack.update(overrides)
    return ack


# ---------------------------------------------------------------------------
# 1. Handoff payload validation
# ---------------------------------------------------------------------------


def test_validate_handoff_payload_empty_dict():
    errors = validate_handoff_payload({})
    assert errors


@pytest.mark.parametrize(
    "missing_field",
    ["old_cid", "new_cid", "phase", "handoff_digest", "adopted_descendants"],
)
def test_validate_handoff_payload_missing_required_field(missing_field):
    payload = _make_handoff()
    payload.pop(missing_field)
    errors = validate_handoff_payload(payload)
    assert errors
    assert any(missing_field in e for e in errors)


def test_validate_handoff_payload_invalid_phase():
    errors = validate_handoff_payload(_make_handoff(phase="not_a_real_phase"))
    assert errors
    assert any("phase" in e for e in errors)


@pytest.mark.parametrize(
    "bad_descendants",
    ["child-1", 123, {"child-1": True}, [123], [""]],
)
def test_validate_handoff_payload_invalid_adopted_descendants(bad_descendants):
    errors = validate_handoff_payload(_make_handoff(adopted_descendants=bad_descendants))
    assert errors


def test_validate_handoff_payload_valid():
    assert validate_handoff_payload(_make_handoff()) == []


# ---------------------------------------------------------------------------
# 2. Successor ACK validation
# ---------------------------------------------------------------------------


def test_validate_successor_ack_missing():
    errors = validate_successor_ack(_make_handoff(), None)
    assert errors


def test_validate_successor_ack_wrong_digest():
    errors = validate_successor_ack(
        _make_handoff(),
        _make_ack(handoff_digest="sha256:wrong"),
    )
    assert any("digest" in e.lower() for e in errors)


def test_validate_successor_ack_wrong_new_cid():
    errors = validate_successor_ack(
        _make_handoff(),
        _make_ack(new_cid="new-wrong"),
    )
    assert any("new_cid" in e for e in errors)


def test_validate_successor_ack_wrong_old_cid():
    errors = validate_successor_ack(
        _make_handoff(),
        _make_ack(old_cid="old-wrong"),
    )
    assert any("old_cid" in e for e in errors)


def test_validate_successor_ack_stale():
    now = time.time()
    errors = validate_successor_ack(
        _make_handoff(),
        _make_ack(recorded_epoch=now - 3600),
        max_age_seconds=60,
        now_utc=now,
    )
    assert any("stale" in e.lower() for e in errors)


def test_validate_successor_ack_valid_epoch():
    now = time.time()
    errors = validate_successor_ack(
        _make_handoff(),
        _make_ack(recorded_epoch=now),
        max_age_seconds=300,
        now_utc=now,
    )
    assert errors == []


def test_validate_successor_ack_valid_iso8601_utc():
    now = time.time()
    handoff = _make_handoff()
    ack = {
        "old_cid": handoff["old_cid"],
        "new_cid": handoff["new_cid"],
        "handoff_digest": handoff["handoff_digest"],
        "ack_utc": datetime.fromtimestamp(now, tz=timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
    }
    errors = validate_successor_ack(
        handoff,
        ack,
        max_age_seconds=300,
        now_utc=now,
    )
    assert errors == []


# ---------------------------------------------------------------------------
# 3. Descendant smoke verification
# ---------------------------------------------------------------------------


def test_validate_descendant_smokes_empty_passes():
    assert (
        validate_descendant_smokes(
            _make_handoff(adopted_descendants=[]),
            {"new-002": {"ok": True}},
        )
        == []
    )
    assert (
        validate_descendant_smokes(_make_handoff(adopted_descendants=[]), {})
        != []
    )


def test_validate_descendant_smokes_missing_and_failed_blocks():
    missing_errors = validate_descendant_smokes(
        _make_handoff(adopted_descendants=["c1", "c2"]),
        {"new-002": {"ok": True}, "c1": {"ok": True}},
    )
    assert any("c2" in e for e in missing_errors)

    failed_errors = validate_descendant_smokes(
        _make_handoff(adopted_descendants=["c1"]),
        {"new-002": {"ok": True}, "c1": {"ok": False}},
    )
    assert failed_errors


def test_validate_descendant_smokes_dict_formats():
    assert (
        validate_descendant_smokes(
            _make_handoff(adopted_descendants=["c1", "c2"]),
            {"new-002": {"ok": True}, "c1": {"ok": True}, "c2": {"status": "passed"}},
        )
        == []
    )

    fail_errors = validate_descendant_smokes(
        _make_handoff(adopted_descendants=["c1", "c2"]),
        {"new-002": {"ok": True}, "c1": {"ok": False}, "c2": {"status": "failed"}},
    )
    assert len(fail_errors) == 2


# ---------------------------------------------------------------------------
# 4. RotationJournal full happy path
# ---------------------------------------------------------------------------


def _run_happy_path(
    journal: RotationJournal,
    old_cid: str = "old-001",
    new_cid: str = "new-002",
    digest: str | None = None,
    now: float | None = None,
):
    ts = time.time() if now is None else now
    descendants = ["child-1", "child-2"]
    kwargs = dict(
        old_cid=old_cid,
        new_cid=new_cid,
        adopted_descendants=descendants,
    )
    if digest is not None:
        kwargs["handoff_digest"] = digest
    handoff = _make_handoff(**kwargs)
    ack = {
        "old_cid": old_cid,
        "new_cid": new_cid,
        "handoff_digest": handoff["handoff_digest"],
        "recorded_epoch": ts,
    }
    smoke = {
        new_cid: {"ok": True},
        "child-1": {"ok": True},
        "child-2": {"status": "passed"},
    }

    for phase in ROTATION_PHASES:
        journal.record_phase(
            dict(handoff, phase=phase),
            phase,
            ack=ack if phase in ("ack_recorded", "descendants_adopted", "smoke_verified", "retire_allowed") else None,
            smoke_results=smoke if phase in ("smoke_verified", "retire_allowed") else None,
            now_utc=ts,
        )
    return handoff, ack, smoke, ts


def test_rotation_journal_happy_path(tmp_path: Path):
    journal = RotationJournal(tmp_path / "journal.json")
    _, _, _, ts = _run_happy_path(journal)
    result = journal.verify_retire_allowed("old-001", now_utc=ts)
    assert result["allowed"] is True
    assert result["errors"] == []


# ---------------------------------------------------------------------------
# 5. Fault injection: cannot jump to retire_allowed
# ---------------------------------------------------------------------------


def test_fault_injection_cannot_retire_with_missing_ack(tmp_path: Path):
    journal = RotationJournal(tmp_path / "journal.json")
    handoff = _make_handoff(adopted_descendants=["c1"])
    journal.record_phase(handoff, "handoff_written")
    with pytest.raises(RotationError):
        journal.record_phase(handoff, "retire_allowed")
    assert journal.verify_retire_allowed("old-001")["allowed"] is False


def test_fault_injection_cannot_retire_with_mismatched_or_stale_ack(tmp_path: Path):
    now = time.time()
    journal = RotationJournal(tmp_path / "journal.json")
    handoff = _make_handoff(adopted_descendants=[])
    journal.record_phase(handoff, "handoff_written", now_utc=now)

    bad_ack = _make_ack(handoff_digest="sha256:wrong", recorded_epoch=now)
    with pytest.raises(RotationError):
        journal.record_phase(handoff, "retire_allowed", ack=bad_ack, now_utc=now)

    stale_ack = _make_ack(recorded_epoch=now - 9999)
    with pytest.raises(RotationError):
        journal.record_phase(
            handoff,
            "retire_allowed",
            ack=stale_ack,
            max_age_seconds=30,
            now_utc=now,
        )


def test_fault_injection_cannot_retire_with_failed_smoke(tmp_path: Path):
    now = time.time()
    journal = RotationJournal(tmp_path / "journal.json")
    handoff = _make_handoff(adopted_descendants=["c1"])
    ack = _make_ack(recorded_epoch=now)
    with pytest.raises(RotationError):
        journal.record_phase(
            handoff,
            "retire_allowed",
            ack=ack,
            smoke_results={"c1": {"ok": False}},
            now_utc=now,
        )


# ---------------------------------------------------------------------------
# 6. Idempotent replay & double-retire protection
# ---------------------------------------------------------------------------


def test_idempotent_replay_and_double_retire_protection(tmp_path: Path):
    journal = RotationJournal(tmp_path / "journal.json")
    handoff, ack, smoke, ts = _run_happy_path(journal)

    # Replaying same phase with same new_cid and digest is a no-op.
    replayed = journal.record_phase(
        dict(handoff, phase="retire_allowed"),
        "retire_allowed",
        ack=ack,
        smoke_results=smoke,
        now_utc=ts,
    )
    assert replayed["phase"] == "retire_allowed"

    # Double-retire with different new_cid or digest raises RotationError.
    with pytest.raises(RotationError):
        journal.record_phase(
            dict(handoff, new_cid="new-999", phase="retire_allowed"),
            "retire_allowed",
            now_utc=ts,
        )

    with pytest.raises(RotationError):
        journal.record_phase(
            dict(handoff, handoff_digest="sha256:different", phase="retire_allowed"),
            "retire_allowed",
            now_utc=ts,
        )


# ---------------------------------------------------------------------------
# 7. Interruption recovery at EVERY phase in ROTATION_PHASES
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stop_index", range(len(ROTATION_PHASES)))
def test_interruption_recovery_at_every_phase(tmp_path: Path, stop_index: int):
    now = time.time()
    journal = RotationJournal(tmp_path / f"journal-{stop_index}.json")
    descendants = ["child-1", "child-2"]
    handoff = _make_handoff(adopted_descendants=descendants)
    ack = _make_ack(recorded_epoch=now)
    smoke = {"new-002": {"ok": True}, "child-1": {"ok": True}, "child-2": {"ok": True}}

    for phase in ROTATION_PHASES[: stop_index + 1]:
        journal.record_phase(
            dict(handoff, phase=phase),
            phase,
            ack=ack if phase in ("ack_recorded", "descendants_adopted", "smoke_verified", "retire_allowed") else None,
            smoke_results=smoke if phase in ("smoke_verified", "retire_allowed") else None,
            now_utc=now,
        )

    rec = journal.recover("old-001", now_utc=now)
    expected_phase = ROTATION_PHASES[stop_index]
    assert rec["current_phase"] == expected_phase
    assert rec["adopted_descendants"] == descendants

    if expected_phase == "retire_allowed":
        assert rec["next_phase"] is None
        assert rec["action"] == "retire_pending"
        assert rec["stranded_descendants"] == []
        journal.mark_retired("old-001", now_utc=now)
        rec_done = journal.recover("old-001", now_utc=now)
        assert rec_done["action"] == "noop_already_retired"
        assert journal.verify_retire_allowed("old-001", now_utc=now)["allowed"] is False
    else:
        assert rec["next_phase"] == ROTATION_PHASES[stop_index + 1]
        assert rec["action"] == "resume"
        if expected_phase in ("smoke_verified",):
            assert rec["stranded_descendants"] == []
        else:
            assert rec["stranded_descendants"] == descendants


# ---------------------------------------------------------------------------
# 8. Atomic durability
# ---------------------------------------------------------------------------


def test_atomic_write_json_no_stray_temp_files(tmp_path: Path):
    target = tmp_path / "state.json"
    data = {"ok": True, "phase": "handoff_written"}
    atomic_write_json(target, data)

    assert target.exists()
    assert json.loads(target.read_text(encoding="utf-8")) == data
    leftovers = [p for p in tmp_path.iterdir() if p != target]
    assert leftovers == []


# ---------------------------------------------------------------------------
# 9. CLI entrypoint
# ---------------------------------------------------------------------------


def _run_cli(*args: str):
    return subprocess.run(
        [sys.executable, "-m", "benchmarks.rotation_resilience", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_help():
    proc = _run_cli("--help")
    assert proc.returncode == 0
    assert "verify" in proc.stdout
    assert "recover" in proc.stdout


def test_cli_verify_and_recover(tmp_path: Path):
    journal_path = tmp_path / "journal.json"
    journal = RotationJournal(journal_path)
    _run_happy_path(journal)

    verify_ok = _run_cli("verify", "--journal", str(journal_path), "--old-cid", "old-001")
    assert verify_ok.returncode == 0

    recover_ok = _run_cli("recover", "--journal", str(journal_path), "--old-cid", "old-001")
    assert recover_ok.returncode == 0

    verify_missing = _run_cli("verify", "--journal", str(journal_path), "--old-cid", "does-not-exist")
    assert verify_missing.returncode == 1

    recover_missing = _run_cli("recover", "--journal", str(journal_path), "--old-cid", "does-not-exist")
    assert recover_missing.returncode == 1


# ---------------------------------------------------------------------------
# 10. Astra P1 regression tests
# ---------------------------------------------------------------------------


def test_cannot_skip_phases_on_empty_journal(tmp_path: Path):
    now = time.time()
    journal = RotationJournal(tmp_path / "journal.json")
    handoff = _make_handoff(adopted_descendants=[])
    ack = _make_ack(
        handoff_digest=handoff["handoff_digest"],
        recorded_epoch=now,
    )
    with pytest.raises(RotationError):
        journal.record_phase(
            handoff,
            "retire_allowed",
            ack=ack,
            smoke_results={"new-002": {"ok": True}},
            now_utc=now,
        )


def test_ack_refresh_after_expiry_preserves_phase(tmp_path: Path):
    t0 = time.time() - 600
    journal = RotationJournal(tmp_path / "journal.json")
    handoff, _, _, _ = _run_happy_path(journal, now=t0)

    now = t0 + 600
    assert journal.verify_retire_allowed("old-001", now_utc=now)["allowed"] is False

    fresh_ack = {
        "old_cid": handoff["old_cid"],
        "new_cid": handoff["new_cid"],
        "handoff_digest": handoff["handoff_digest"],
        "recorded_epoch": now,
    }
    updated = journal.record_phase(
        dict(handoff, phase="ack_recorded"),
        "ack_recorded",
        ack=fresh_ack,
        now_utc=now,
    )
    assert updated["phase"] == "retire_allowed"
    assert journal.verify_retire_allowed("old-001", now_utc=now)["allowed"] is True
