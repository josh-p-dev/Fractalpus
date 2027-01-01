"""Transactional SlotStore and RollbackJournal tests (pure stdlib + pytest)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from fractalpus.upgrade_cells.rollback_journal import RollbackJournal
from fractalpus.upgrade_cells.slot_store import SlotStore


def _make_release_source(root: Path, version: str, marker: str) -> Path:
    src = root / f"src-{version}"
    src.mkdir(parents=True, exist_ok=True)
    (src / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    (src / "marker.txt").write_text(marker, encoding="utf-8")
    return src


def test_stage_canary_pass_commit_flow(tmp_path: Path) -> None:
    releases_dir = tmp_path / "releases"
    journal = RollbackJournal(tmp_path / "upgrade_journal.json")
    store = SlotStore(base_dir=releases_dir)

    src_v1 = _make_release_source(tmp_path, "1.0.0", "alpha")
    src_v2 = _make_release_source(tmp_path, "1.1.0", "beta")

    staged_v1 = store.stage_release("1.0.0", src_v1)
    assert staged_v1.is_dir()
    assert (staged_v1 / "marker.txt").read_text(encoding="utf-8") == "alpha"

    canary_seen: list[Path] = []
    store.activate_release(
        "1.0.0",
        canary_check=lambda p: (canary_seen.append(p) is None) and p.is_dir(),
        journal=journal,
    )
    assert canary_seen == [staged_v1]
    assert store.current_release() == "1.0.0"
    assert store.previous_release() is None

    staged_v2 = store.stage_release("1.1.0", src_v2)
    store.activate_release(
        "1.1.0",
        canary_check=lambda p: (p / "marker.txt").read_text(encoding="utf-8") == "beta",
        journal=journal,
    )
    assert staged_v2.is_dir()
    assert store.current_release() == "1.1.0"
    assert store.previous_release() == "1.0.0"

    releases = store.list_releases()
    assert "1.0.0" in releases
    assert "1.1.0" in releases

    latest = journal.read_latest()
    assert latest is not None
    assert latest["state"] == "COMMITTED"
    assert latest["from_version"] == "1.0.0"
    assert latest["to_version"] == "1.1.0"


def test_canary_false_auto_reverts_under_200ms(tmp_path: Path) -> None:
    releases_dir = tmp_path / "releases"
    journal_path = tmp_path / "upgrade_journal.json"
    journal = RollbackJournal(journal_path)
    store = SlotStore(base_dir=releases_dir)

    store.stage_release("1.0.0", _make_release_source(tmp_path, "1.0.0", "good"))
    store.activate_release("1.0.0", canary_check=lambda _p: True, journal=journal)

    store.stage_release("2.0.0", _make_release_source(tmp_path, "2.0.0", "bad"))
    t0 = time.perf_counter()
    with pytest.raises(RuntimeError):
        store.activate_release("2.0.0", canary_check=lambda _p: False, journal=journal)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 200.0
    assert store.current_release() == "1.0.0"

    data = json.loads(journal_path.read_text(encoding="utf-8"))
    entries = data if isinstance(data, list) else data.get("entries", [])
    assert entries[-1]["state"] == "ROLLED_BACK"
    assert journal.read_latest()["state"] == "ROLLED_BACK"


def test_canary_exception_auto_reverts_under_200ms(tmp_path: Path) -> None:
    releases_dir = tmp_path / "releases"
    journal_path = tmp_path / "upgrade_journal.json"
    journal = RollbackJournal(journal_path)
    store = SlotStore(base_dir=releases_dir)

    store.stage_release("1.0.0", _make_release_source(tmp_path, "1.0.0", "good"))
    store.activate_release("1.0.0", canary_check=lambda _p: True, journal=journal)

    store.stage_release("2.1.0", _make_release_source(tmp_path, "2.1.0", "boom"))

    def _exploding_canary(_p: Path) -> bool:
        raise RuntimeError("canary exploded")

    t0 = time.perf_counter()
    with pytest.raises(RuntimeError):
        store.activate_release("2.1.0", canary_check=_exploding_canary, journal=journal)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 200.0
    assert store.current_release() == "1.0.0"

    raw = json.loads(journal_path.read_text(encoding="utf-8"))
    entries = raw if isinstance(raw, list) else raw.get("entries", [])
    assert entries[-1]["state"] == "ROLLED_BACK"
    assert journal.read_latest()["state"] == "ROLLED_BACK"


def test_manual_rollback_after_commit_under_200ms(tmp_path: Path) -> None:
    releases_dir = tmp_path / "releases"
    journal = RollbackJournal(tmp_path / "upgrade_journal.json")
    store = SlotStore(base_dir=releases_dir)

    store.stage_release("1.0.0", _make_release_source(tmp_path, "1.0.0", "v1"))
    store.activate_release("1.0.0", canary_check=lambda _p: True, journal=journal)

    store.stage_release("1.2.0", _make_release_source(tmp_path, "1.2.0", "v2"))
    store.activate_release("1.2.0", canary_check=lambda _p: True, journal=journal)
    assert store.current_release() == "1.2.0"
    assert store.previous_release() == "1.0.0"

    t0 = time.perf_counter()
    reverted = store.rollback(reason="post_commit_regression", journal=journal)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 200.0
    assert reverted.is_dir()
    assert store.current_release() == "1.0.0"

    latest = journal.read_latest()
    assert latest is not None
    assert latest["state"] == "ROLLED_BACK"
    assert latest["reason"] == "post_commit_regression"


@pytest.mark.parametrize(
    "bad_version",
    [
        "../",
        "a/b",
        "a\\b",
        "",
        "   ",
        ".hidden",
        "1.0..0",
    ],
)
def test_invalid_version_strings_fail_closed(tmp_path: Path, bad_version: str) -> None:
    store = SlotStore(base_dir=tmp_path / "releases")
    src = _make_release_source(tmp_path, "valid", "payload")

    with pytest.raises(ValueError):
        store.stage_release(bad_version, src)

    with pytest.raises(ValueError):
        store.activate_release(bad_version)


def test_rollback_journal_rejects_invalid_transitions(tmp_path: Path) -> None:
    journal = RollbackJournal(tmp_path / "upgrade_journal.json")

    journal.record_transition(None, "1.0.0", "STAGING", reason="start")
    with pytest.raises(ValueError):
        journal.record_transition(None, "1.0.0", "COMMITTED", reason="skip_canary")

    journal.record_transition("1.0.0", "1.1.0", "CANARY", reason="check")
    journal.record_transition("1.1.0", "1.0.0", "ROLLED_BACK", reason="failed")
    with pytest.raises(ValueError):
        journal.record_transition("1.0.0", "1.1.0", "COMMITTED", reason="after_rollback")
