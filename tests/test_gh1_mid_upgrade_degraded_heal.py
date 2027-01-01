"""Behavioral tests for GH-1 (#9111) mid-upgrade degraded-organ self-heal verifier."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.upgrade_cells.mid_upgrade_degraded_heal_verifier import (
    DEGRADED_ORGANS_FILENAME,
    HEALED_ORGANS_FILENAME,
    heal_mid_upgrade_degraded_organs,
)
from fractalpus.upgrade_cells.rollback_journal import (
    CANARY,
    COMMITTED,
    ROLLED_BACK,
    STAGING,
    RollbackJournal,
)


def _write_journal_entries(path: Path, entries: list[dict[str, object]]) -> RollbackJournal:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
    return RollbackJournal(path)


def _write_degraded_rows(path: Path, rows: list[dict[str, object]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(json.dumps(r, separators=(",", ":")) for r in rows) + "\n"
    path.write_text(content, encoding="utf-8")
    return path


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_heals_importable_module_and_retains_unimportable_in_committed_window(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    journal_path = ops_dir / "rollback_journal.json"
    _write_journal_entries(
        journal_path,
        [
            {
                "timestamp": "2027-01-01T21:10:00Z",
                "from_version": "1.0.0",
                "to_version": "1.1.0",
                "state": STAGING,
                "reason": "stage",
                "elapsed_ms": 10.0,
                "pid": 101,
            },
            {
                "timestamp": "2027-01-01T21:12:00Z",
                "from_version": "1.0.0",
                "to_version": "1.1.0",
                "state": CANARY,
                "reason": "canary",
                "elapsed_ms": 20.0,
                "pid": 101,
            },
            {
                "timestamp": "2027-01-01T21:15:00Z",
                "from_version": "1.0.0",
                "to_version": "1.1.0",
                "state": COMMITTED,
                "reason": "commit",
                "elapsed_ms": 30.0,
                "pid": 101,
            },
        ],
    )

    degraded_path = ops_dir / DEGRADED_ORGANS_FILENAME
    healed_path = ops_dir / HEALED_ORGANS_FILENAME
    _write_degraded_rows(
        degraded_path,
        [
            {
                "utc": "2027-01-01T21:13:06Z",
                "organ": "rollback_journal",
                "context": "import",
                "error_type": "ModuleNotFoundError",
                "error": "No module named 'fractalpus.upgrade_cells.rollback_journal'",
                "count": 1,
            },
            {
                "utc": "2027-01-01T21:13:30Z",
                "organ": "fake_organ",
                "context": "import",
                "error_type": "ModuleNotFoundError",
                "error": "No module named 'nonexistent_fake_pkg_gh1_9111.submod'",
                "count": 1,
            },
        ],
    )

    result = heal_mid_upgrade_degraded_organs(
        ops_dir=ops_dir,
        journal_path=journal_path,
    )

    assert result.committed_windows_checked == 1
    assert result.healed_count == 1
    assert result.remaining_count == 1
    assert result.remaining_real_errors == 1

    remaining = _read_jsonl(degraded_path)
    assert len(remaining) == 1
    assert "nonexistent_fake_pkg_gh1_9111.submod" in str(remaining[0]["error"])

    healed = _read_jsonl(healed_path)
    assert len(healed) == 1
    assert healed[0]["verified_module"] == "fractalpus.upgrade_cells.rollback_journal"
    assert healed[0]["heal_reason"] == "mid_upgrade_module_now_importable"
    assert isinstance(healed[0]["healed_utc"], str) and healed[0]["healed_utc"]
    assert healed[0]["upgrade_window"]["to_version"] == "1.1.0"


def test_preserves_out_of_window_and_non_module_not_found_errors(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    journal_path = ops_dir / "rollback_journal.json"
    _write_journal_entries(
        journal_path,
        [
            {
                "timestamp": "2027-01-01T21:10:00Z",
                "from_version": "1.0.0",
                "to_version": "1.1.0",
                "state": STAGING,
                "reason": "stage",
                "elapsed_ms": 5.0,
                "pid": 202,
            },
            {
                "timestamp": "2027-01-01T21:15:00Z",
                "from_version": "1.0.0",
                "to_version": "1.1.0",
                "state": COMMITTED,
                "reason": "commit",
                "elapsed_ms": 15.0,
                "pid": 202,
            },
        ],
    )

    degraded_path = ops_dir / DEGRADED_ORGANS_FILENAME
    healed_path = ops_dir / HEALED_ORGANS_FILENAME
    _write_degraded_rows(
        degraded_path,
        [
            {
                "utc": "2027-01-01T21:09:59Z",
                "organ": "json_organ",
                "context": "import",
                "error_type": "ModuleNotFoundError",
                "error": "No module named 'json'",
                "count": 1,
            },
            {
                "utc": "2027-01-01T21:15:01Z",
                "organ": "pathlib_organ",
                "context": "import",
                "error_type": "ModuleNotFoundError",
                "error": "No module named 'pathlib'",
                "count": 1,
            },
            {
                "utc": "2027-01-01T21:12:00Z",
                "organ": "runtime_organ",
                "context": "exec",
                "error_type": "RuntimeError",
                "error": "No module named 'json'",
                "count": 1,
            },
        ],
    )

    result = heal_mid_upgrade_degraded_organs(
        ops_dir=ops_dir,
        journal_path=journal_path,
    )

    assert result.healed_count == 0
    assert result.remaining_count == 3
    assert result.remaining_real_errors == 3
    assert len(_read_jsonl(degraded_path)) == 3
    assert not healed_path.exists()


@pytest.mark.parametrize(
    "states",
    [
        [STAGING],
        [STAGING, CANARY],
        [STAGING, ROLLED_BACK],
        [STAGING, CANARY, ROLLED_BACK],
    ],
)
def test_uncommitted_or_rolled_back_windows_do_not_archive(
    tmp_path: Path, states: list[str]
) -> None:
    ops_dir = tmp_path / ".ops"
    journal_path = ops_dir / "rollback_journal.json"
    entries = [
        {
            "timestamp": f"2027-01-01T21:1{idx}:00Z",
            "from_version": "1.0.0",
            "to_version": "1.1.0",
            "state": state,
            "reason": state.lower(),
            "elapsed_ms": float(idx),
            "pid": 303,
        }
        for idx, state in enumerate(states)
    ]
    _write_journal_entries(journal_path, entries)

    degraded_path = ops_dir / DEGRADED_ORGANS_FILENAME
    healed_path = ops_dir / HEALED_ORGANS_FILENAME
    _write_degraded_rows(
        degraded_path,
        [
            {
                "timestamp": "2027-01-01T21:10:30Z",
                "organ": "json_mod",
                "context": "import",
                "error_type": "ModuleNotFoundError",
                "error": "No module named 'json'",
                "count": 1,
            }
        ],
    )

    result = heal_mid_upgrade_degraded_organs(
        ops_dir=ops_dir,
        journal_path=journal_path,
    )

    assert result.committed_windows_checked == 0
    assert result.healed_count == 0
    assert result.remaining_count == 1
    assert len(_read_jsonl(degraded_path)) == 1
    assert not healed_path.exists()


def test_rollback_journal_wiring_on_committed_heals_end_to_end(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    journal = RollbackJournal(ops_dir / "rollback_journal.json")

    journal.record_transition("1.0.0", "1.1.0", STAGING, reason="begin")
    journal.record_transition("1.0.0", "1.1.0", CANARY, reason="probe")

    # Simulate a transient ModuleNotFoundError written while upgrade is in flight.
    degraded_path = ops_dir / DEGRADED_ORGANS_FILENAME
    _write_degraded_rows(
        degraded_path,
        [
            {
                "utc": journal.history()[0]["timestamp"],
                "organ": "json_loader",
                "context": "import",
                "error_type": "ModuleNotFoundError",
                "error": "No module named 'json'",
                "count": 1,
            }
        ],
    )

    # Committing with ops_dir triggers self-heal for the committed window.
    journal.record_transition(
        "1.0.0",
        "1.1.0",
        COMMITTED,
        reason="canary passed",
        ops_dir=ops_dir,
    )

    assert len(journal.committed_windows()) == 1
    assert _read_jsonl(degraded_path) == []
    healed = _read_jsonl(ops_dir / HEALED_ORGANS_FILENAME)
    assert len(healed) == 1
    assert healed[0]["verified_module"] == "json"


def test_grace_buffer_and_module_fallback(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    journal_path = ops_dir / "rollback_journal.json"
    _write_journal_entries(
        journal_path,
        [
            {
                "timestamp": "2027-01-01T21:10:00Z",
                "from_version": "1.0.0",
                "to_version": "1.1.0",
                "state": STAGING,
                "reason": "stage",
                "elapsed_ms": 1.0,
                "pid": 404,
            },
            {
                "timestamp": "2027-01-01T21:11:00Z",
                "from_version": "1.0.0",
                "to_version": "1.1.0",
                "state": COMMITTED,
                "reason": "commit",
                "elapsed_ms": 2.0,
                "pid": 404,
            },
        ],
    )

    degraded_path = ops_dir / DEGRADED_ORGANS_FILENAME
    _write_degraded_rows(
        degraded_path,
        [
            {
                "utc": "2027-01-01T21:11:03Z",
                "organ": "pathlib",
                "context": "import",
                "error_type": "ModuleNotFoundError",
                "error": "import failed transiently",
                "count": 1,
            }
        ],
    )

    # Without grace buffer, 3 seconds after COMMITTED is preserved.
    r0 = heal_mid_upgrade_degraded_organs(ops_dir=ops_dir, journal_path=journal_path)
    assert r0.healed_count == 0
    assert r0.remaining_count == 1

    # With a 5s grace buffer, fallback to organ="pathlib" verifies and heals.
    r1 = heal_mid_upgrade_degraded_organs(
        ops_dir=ops_dir,
        journal_path=journal_path,
        grace_seconds=5.0,
    )
    assert r1.healed_count == 1
    assert r1.remaining_count == 0
    assert _read_jsonl(ops_dir / HEALED_ORGANS_FILENAME)[0]["verified_module"] == "pathlib"
