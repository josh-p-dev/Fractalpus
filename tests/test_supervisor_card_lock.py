"""Behavioral tests for `_card_file_lock` context manager and `_stamp_retired_shift_cards`."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.supervisor import common
from fractalpus.supervisor.cards import _stamp_retired_shift_cards
from fractalpus.supervisor.common import _card_file_lock, _is_card_lock_held


def test_card_file_lock_contextmanager_and_reentrant(tmp_path: Path) -> None:
    card_path = tmp_path / "card.json"
    card_path.write_text(json.dumps({"conversation_id": "cid-1"}), encoding="utf-8")

    assert not _is_card_lock_held(card_path)
    with _card_file_lock(card_path):
        assert _is_card_lock_held(card_path)
        with _card_file_lock(card_path):
            assert _is_card_lock_held(card_path)
        # Re-entrant exit must not drop the outer lock.
        assert _is_card_lock_held(card_path)
    assert not _is_card_lock_held(card_path)


def test_card_file_lock_releases_on_exception(tmp_path: Path) -> None:
    card_path = tmp_path / "card.json"
    card_path.write_text("{}", encoding="utf-8")

    with pytest.raises(RuntimeError, match="boom"):
        with _card_file_lock(card_path):
            assert _is_card_lock_held(card_path)
            raise RuntimeError("boom")

    assert not _is_card_lock_held(card_path)


def test_card_file_lock_fallback_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(common, "_bus_io_file_lock", None)
    card_path = tmp_path / "card.json"
    card_path.write_text("{}", encoding="utf-8")

    with _card_file_lock(card_path):
        assert _is_card_lock_held(card_path)
        with _card_file_lock(card_path):
            assert _is_card_lock_held(card_path)
        assert _is_card_lock_held(card_path)
    assert not _is_card_lock_held(card_path)


def test_stamp_retired_shift_cards_end_to_end(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    cid = "test-cid-2171"
    card_path = shifts_dir / f"{cid}.json"
    card_path.write_text(
        json.dumps(
            {
                "conversation_id": cid,
                "status": "running",
                "active": True,
                "retired": False,
                "archived": False,
            }
        ),
        encoding="utf-8",
    )

    updated = _stamp_retired_shift_cards(
        cid,
        archived=True,
        shifts_dir=str(shifts_dir),
        now_utc="2026-12-25T17:00:00Z",
        retired_by="test-runner",
        retire_reason="unit-test",
    )

    assert updated == [str(card_path)]
    data = json.loads(card_path.read_text(encoding="utf-8"))
    assert data["status"] == "retired"
    assert data["retired"] is True
    assert data["active"] is False
    assert data["archived"] is True
    assert data["retired_utc"] == "2026-12-25T17:00:00Z"
    assert data["retired_by"] == "test-runner"
    assert data["retire_reason"] == "unit-test"
    assert not _is_card_lock_held(card_path)
