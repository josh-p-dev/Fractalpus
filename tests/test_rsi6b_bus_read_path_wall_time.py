"""RSI-6B (#9694): Live python -I read-path wall-time & parity tests for bus directory & status."""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import textwrap

from fractalpus.bus.directory import list_bus_directory
from fractalpus.bus.status import (
    _is_card_retired_local,
    _is_stale_age_card_local,
    _load_shift_cards_with_errors,
)

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _make_realistic_shifts_fixture(root: pathlib.Path, *, archived_count: int = 520, active_count: int = 12) -> pathlib.Path:
    shifts = root / ".ops" / "shifts"
    active = shifts / "active"
    archive = shifts / "archive" / "2026-12"
    runs = root / ".ops" / "runs"
    for d in (shifts, active, archive, runs):
        d.mkdir(parents=True, exist_ok=True)

    for i in range(archived_count):
        cid = f"arch-{i:04d}"
        (archive / f"{cid}.json").write_text(
            json.dumps({"conversation_id": cid, "slot": f"slot-arch-{i}", "status": "RETIRED"}),
            encoding="utf-8",
        )
    # One run pcp_card whose CID matches an archived filename stem (must be suppressed when include_retired=False)
    suppressed_dir = runs / "arch-0001"
    suppressed_dir.mkdir(parents=True, exist_ok=True)
    (suppressed_dir / "pcp_card.json").write_text(
        json.dumps({"conversation_id": "arch-0001", "slot": "slot-arch-1", "status": "RUNNING"}),
        encoding="utf-8",
    )

    for i in range(active_count):
        cid = f"act-{i:04d}"
        (active / f"{cid}.json").write_text(
            json.dumps(
                {
                    "conversation_id": cid,
                    "slot": f"slot-act-{i}",
                    "status": "RUNNING",
                    "updated_utc": "2027-01-01T00:00:00+00:00",
                }
            ),
            encoding="utf-8",
        )

    # Root files for list_bus_directory filtering checks
    (shifts / "root-001.json").write_text(json.dumps({"conversation_id": "root-001"}), encoding="utf-8")
    (shifts / "DONE.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")
    (shifts / ".hidden.json").write_text(json.dumps({"hidden": True}), encoding="utf-8")
    (shifts / "foo.staleness.json").write_text(json.dumps({"stale": True}), encoding="utf-8")
    (shifts / "bar.staleness").write_text("stale", encoding="utf-8")
    (shifts / "notes.txt").write_text("ignore", encoding="utf-8")
    return shifts


def test_list_bus_directory_filters_and_lazy_rotate_shift(tmp_path: pathlib.Path) -> None:
    shifts = _make_realistic_shifts_fixture(tmp_path, archived_count=5, active_count=2)
    result = list_bus_directory(shifts, binary_path="", use_cache=False)
    assert result["ok"] is True
    assert result["entries"] == ["root-001.json"]
    assert result["count"] == 1

    # Lazy export in isolated python -I subprocess
    code = textwrap.dedent(
        f"""
        import sys
        sys.path.insert(0, {str(_REPO_ROOT)!r})
        import fractalpus.bus.directory as d
        assert "fractalpus.bus.rotate_shift" not in sys.modules, "rotate_shift eagerly imported"
        fn = d.rotate_shift
        assert callable(fn)
        assert "fractalpus.bus.rotate_shift" in sys.modules
        print("OK")
        """
    )
    proc = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "OK" in proc.stdout


def test_load_shift_cards_include_retired_parity(tmp_path: pathlib.Path) -> None:
    shifts = _make_realistic_shifts_fixture(tmp_path, archived_count=10, active_count=3)

    active_cards, active_errs = _load_shift_cards_with_errors(shifts, include_retired=False)
    assert active_errs == 0
    assert "act-0000" in active_cards
    assert "root-001" in active_cards
    assert "arch-0001" not in active_cards
    assert "arch-0005" not in active_cards

    all_cards, all_errs = _load_shift_cards_with_errors(shifts, include_retired=True)
    assert all_errs == 0
    assert "act-0000" in all_cards
    assert "arch-0001" in all_cards
    assert all_cards["arch-0001"]["retired"] is True
    assert all_cards["arch-0001"]["status"] == "RETIRED"


def test_local_helpers_parity() -> None:
    assert _is_card_retired_local({"status": "RETIRED"}) is True
    assert _is_card_retired_local({"status": "archived"}) is True
    assert _is_card_retired_local({"retired": True}) is True
    assert _is_card_retired_local({"title": "[SHIFT-ENDED] old"}) is True
    assert _is_card_retired_local({"status": "RUNNING", "title": "active"}) is False
    assert _is_stale_age_card_local({"updated_utc": "2020-01-01T00:00:00Z"}, max_age_hours=24.0) is True
    assert _is_stale_age_card_local({"updated_utc": "2020-01-01T00:00:00Z"}, max_age_hours=0.0) is False


def test_real_python_isolated_wall_time_fixture(tmp_path: pathlib.Path) -> None:
    shifts = _make_realistic_shifts_fixture(tmp_path, archived_count=520, active_count=12)
    code = textwrap.dedent(
        f"""
        import sys, time
        sys.path.insert(0, {str(_REPO_ROOT)!r})
        t0 = time.perf_counter()
        from fractalpus.bus.directory import list_bus_directory
        d_res = list_bus_directory({str(shifts)!r}, binary_path="", use_cache=False)
        d_ms = (time.perf_counter() - t0) * 1000.0
        assert d_res["ok"] is True and d_res["entries"] == ["root-001.json"]

        t1 = time.perf_counter()
        from fractalpus.bus.status import _load_shift_cards_with_errors
        cards, errs = _load_shift_cards_with_errors({str(shifts)!r}, include_retired=False)
        s_ms = (time.perf_counter() - t1) * 1000.0
        assert errs == 0
        assert "act-0000" in cards and "arch-0001" not in cards
        print(f"DIR_MS={{d_ms:.1f}} STATUS_LOAD_MS={{s_ms:.1f}} COUNT={{len(cards)}}")
        """
    )
    proc = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "DIR_MS=" in proc.stdout and "STATUS_LOAD_MS=" in proc.stdout
