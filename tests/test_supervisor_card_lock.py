"""Behavioral tests for `_card_file_lock` context manager and `_stamp_retired_shift_cards`."""
from __future__ import annotations

import importlib.util
import json
import sys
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
    # Exercise the real ImportError fallback branch without mutating private attrs
    # on the shared `fractalpus.supervisor.common` module.
    monkeypatch.setitem(sys.modules, "fractalpus.bus_io", None)
    spec = importlib.util.spec_from_file_location(
        "_supervisor_common_fallback_test",
        Path(common.__file__),
    )
    assert spec is not None and spec.loader is not None
    fallback_common = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fallback_common)

    card_path = tmp_path / "card.json"
    card_path.write_text("{}", encoding="utf-8")

    with fallback_common._card_file_lock(card_path):
        assert fallback_common._is_card_lock_held(card_path)
        assert (tmp_path / ".card.json.lock").exists()
        with fallback_common._card_file_lock(card_path):
            assert fallback_common._is_card_lock_held(card_path)
        assert fallback_common._is_card_lock_held(card_path)
    assert not fallback_common._is_card_lock_held(card_path)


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
