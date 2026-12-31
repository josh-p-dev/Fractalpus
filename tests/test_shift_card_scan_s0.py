"""Behavioral and Python-vs-Blood parity tests for shift_card_scan_s0."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus.shift_card_scan_bridge import (
    resolve_shift_card_scan_s0_binary,
    scan_done_manifests,
    scan_shift_cards,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
_BOM = b"\xef\xbb\xbf"


def _write_json(path: Path, data: Any, *, boms: int = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (_BOM * boms) + json.dumps(data).encode("utf-8")
    path.write_bytes(raw)


def _populate_mixed_shifts(
    shifts_dir: Path,
    done_dir: Path,
    *,
    count: int = 200,
) -> dict[str, int]:
    shifts_dir.mkdir(parents=True, exist_ok=True)
    done_dir.mkdir(parents=True, exist_ok=True)

    active_statuses = ("active", "running", "in_progress", "in-progress")
    retired_statuses = ("retired", "archived", "closed")
    stale_statuses = ("stale", "expired", "orphaned")

    counts = {
        "total_scanned": count,
        "active_count": 0,
        "retired_count": 0,
        "stale_count": 0,
        "corrupt_count": 0,
        "ignored_sidecars": 0,
    }

    for i in range(count):
        name = f"card_{i:03d}.json"
        cid = f"cid-{i:03d}"
        slot = f"slot-{i:03d}"
        boms = 1 if i % 7 == 0 else (2 if i % 19 == 0 else 0)
        mod = i % 10
        if mod == 0:
            (shifts_dir / name).write_bytes((_BOM * boms) + b"{broken-json")
            counts["corrupt_count"] += 1
        elif mod in (1, 2, 3, 4):
            status = active_statuses[i % len(active_statuses)]
            _write_json(
                shifts_dir / name,
                {
                    "conversation_id": cid,
                    "slot": slot,
                    "level": "L3",
                    "role": "builder",
                    "status": status.upper() if i % 2 == 0 else status,
                },
                boms=boms,
            )
            counts["active_count"] += 1
        elif mod in (5, 6, 7):
            status = retired_statuses[i % len(retired_statuses)]
            _write_json(
                shifts_dir / name,
                {
                    "conversation_id": cid,
                    "slot": slot,
                    "level": "L2",
                    "role": "lead",
                    "status": status,
                },
                boms=boms,
            )
            counts["retired_count"] += 1
        else:
            status = stale_statuses[i % len(stale_statuses)]
            _write_json(
                shifts_dir / name,
                {
                    "conversation_id": cid,
                    "slot": slot,
                    "level": "L1",
                    "role": "coord",
                    "status": status,
                },
                boms=boms,
            )
            counts["stale_count"] += 1

        if i % 10 == 1:
            _write_json(done_dir / cid / "DONE.json", {"conversation_id": cid, "status": "done"})
        elif i % 10 == 5:
            _write_json(shifts_dir / cid / "DONE.json", {"conversation_id": cid, "status": "ok"})

    # Add sidecars (ignored)
    for sidecar in ("a.staleness", "b.STALENESS.JSON", "notes.txt", "scratch.tmp"):
        (shifts_dir / sidecar).write_text("sidecar", encoding="utf-8")
        counts["ignored_sidecars"] += 1

    # Add a plain directory (must not be counted as card or sidecar)
    (shifts_dir / "nested_dir").mkdir(exist_ok=True)
    return counts


def test_bom_stripping_single_and_double(tmp_path: Path) -> None:
    shifts = tmp_path / "shifts"
    shifts.mkdir()
    _write_json(
        shifts / "01_single.json",
        {"conversation_id": "c1", "slot": "s1", "level": "L1", "role": "lead", "status": "ACTIVE"},
        boms=1,
    )
    _write_json(
        shifts / "02_double.json",
        {"conversation_id": "c2", "slot": "s2", "level": "L2", "role": "worker", "status": "retired"},
        boms=2,
    )
    _write_json(
        shifts / "03_plain.json",
        {"conversation_id": "c3", "slot": "s3", "level": "L3", "role": "qa", "status": "stale"},
        boms=0,
    )

    res = scan_shift_cards(shifts, force_python=True)
    assert res["ok"] is True
    assert res["op"] == "scan_shift_cards"
    assert res["backend"] == "python_fallback"
    assert res["used_native"] is False
    assert res["fallback_reason"] == "force_python"
    assert res["total_scanned"] == 3
    assert res["active_count"] == 1
    assert res["retired_count"] == 1
    assert res["stale_count"] == 1
    assert res["corrupt_count"] == 0

    by_name = {c["file_name"]: c for c in res["cards"]}
    assert [c["file_name"] for c in res["cards"]] == ["01_single.json", "02_double.json", "03_plain.json"]
    assert by_name["01_single.json"]["bom_stripped"] is True
    assert by_name["01_single.json"]["status"] == "ACTIVE"
    assert by_name["02_double.json"]["bom_stripped"] is True
    assert by_name["02_double.json"]["status"] == "retired"
    assert by_name["03_plain.json"]["bom_stripped"] is False
    assert by_name["03_plain.json"]["status"] == "stale"


def test_sidecar_filtering_and_directories_ignored(tmp_path: Path) -> None:
    shifts = tmp_path / "shifts"
    shifts.mkdir()
    _write_json(shifts / "valid.json", {"conversation_id": "c1", "status": "running"})
    (shifts / "c1.staleness").write_text("stale", encoding="utf-8")
    (shifts / "c2.staleness.json").write_text("{}", encoding="utf-8")
    (shifts / "c3.STALENESS.JSON").write_text("{}", encoding="utf-8")
    (shifts / "readme.txt").write_text("hello", encoding="utf-8")
    (shifts / "temp.tmp").write_text("tmp", encoding="utf-8")
    (shifts / "subdir").mkdir()

    res = scan_shift_cards(shifts, force_python=True)
    assert res["ok"] is True
    assert res["total_scanned"] == 1
    assert res["active_count"] == 1
    assert res["ignored_sidecars"] == 5
    assert [c["file_name"] for c in res["cards"]] == ["valid.json"]


def test_corrupt_json_non_object_and_invalid_utf8(tmp_path: Path) -> None:
    shifts = tmp_path / "shifts"
    shifts.mkdir()
    (shifts / "01_bad_utf8.json").write_bytes(_BOM + b"\xff\xfe\x80")
    (shifts / "02_bad_json.json").write_bytes(b"{not valid json")
    (shifts / "03_array.json").write_bytes(b"[1, 2, 3]")
    (shifts / "04_scalar.json").write_bytes(b'"just a string"')

    res = scan_shift_cards(shifts, force_python=True)
    assert res["ok"] is True
    assert res["total_scanned"] == 4
    assert res["corrupt_count"] == 4
    by_name = {c["file_name"]: c for c in res["cards"]}
    assert by_name["01_bad_utf8.json"]["parse_error"] == "invalid_utf8"
    assert by_name["01_bad_utf8.json"]["bom_stripped"] is True
    assert by_name["02_bad_json.json"]["parse_error"] == "invalid_json"
    assert by_name["03_array.json"]["parse_error"] == "invalid_json"
    assert by_name["04_scalar.json"]["parse_error"] == "invalid_json"


def test_status_classification_including_custom(tmp_path: Path) -> None:
    shifts = tmp_path / "shifts"
    shifts.mkdir()
    statuses = [
        ("01.json", "active"),
        ("02.json", "running"),
        ("03.json", "in_progress"),
        ("04.json", "in-progress"),
        ("05.json", "retired"),
        ("06.json", "archived"),
        ("07.json", "closed"),
        ("08.json", "stale"),
        ("09.json", "expired"),
        ("10.json", "orphaned"),
        ("11.json", "paused"),
    ]
    for fname, status in statuses:
        _write_json(shifts / fname, {"conversation_id": fname, "status": status})

    res = scan_shift_cards(shifts, force_python=True)
    assert res["ok"] is True
    assert res["total_scanned"] == 11
    assert res["active_count"] == 4
    assert res["retired_count"] == 3
    assert res["stale_count"] == 3
    assert res["corrupt_count"] == 0
    by_name = {c["file_name"]: c for c in res["cards"]}
    assert by_name["11.json"]["status"] == "paused"
    assert by_name["11.json"]["parse_error"] == ""


def test_done_present_detection_paths(tmp_path: Path) -> None:
    shifts = tmp_path / "shifts"
    done_dir = tmp_path / "done"
    shifts.mkdir()
    done_dir.mkdir()

    _write_json(shifts / "a_by_cid_dir.json", {"conversation_id": "cid-a", "slot": "s-a", "status": "active"})
    _write_json(done_dir / "cid-a" / "DONE.json", {"status": "done"})

    _write_json(shifts / "b_by_slot_dir.json", {"conversation_id": "cid-b", "slot": "s-b", "status": "active"})
    _write_json(done_dir / "s-b" / "DONE.json", {"status": "done"})

    _write_json(shifts / "c_by_cid_file.json", {"conversation_id": "cid-c", "slot": "s-c", "status": "active"})
    _write_json(done_dir / "cid-c.DONE.json", {"status": "done"})

    _write_json(shifts / "d_sibling.json", {"conversation_id": "cid-d", "slot": "s-d", "status": "active"})
    _write_json(shifts / "cid-d" / "DONE.json", {"status": "done"})

    _write_json(shifts / "e_none.json", {"conversation_id": "cid-e", "slot": "s-e", "status": "active"})

    res = scan_shift_cards(shifts, done_dir=done_dir, force_python=True)
    by_name = {c["file_name"]: c for c in res["cards"]}
    assert by_name["a_by_cid_dir.json"]["done_present"] is True
    assert by_name["b_by_slot_dir.json"]["done_present"] is True
    assert by_name["c_by_cid_file.json"]["done_present"] is True
    assert by_name["d_sibling.json"]["done_present"] is True
    assert by_name["e_none.json"]["done_present"] is False


def test_200_card_scan_accuracy(tmp_path: Path) -> None:
    shifts = tmp_path / "shifts"
    done_dir = tmp_path / "done"
    expected = _populate_mixed_shifts(shifts, done_dir, count=200)

    res = scan_shift_cards(shifts, done_dir=done_dir, force_python=True)
    assert res["ok"] is True
    for key, value in expected.items():
        assert res[key] == value, f"Mismatch for {key}: got {res[key]}, expected {value}"
    assert len(res["cards"]) == 200
    names = [c["file_name"] for c in res["cards"]]
    assert names == sorted(names)


def test_scan_done_manifests_recursive(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    _write_json(
        root / "a" / "DONE.json",
        {"conversation_id": "c-a", "slot": "s1", "level": "L3", "role": "dev", "status": "completed"},
        boms=1,
    )
    _write_json(
        root / "b" / "nested" / "done.json",
        {"conversation_id": "c-b", "slot": "s2", "level": "L2", "role": "qa", "status": "DONE"},
    )
    _write_json(
        root / "c" / "DONE.json",
        {"conversation_id": "c-c", "slot": "s3", "level": "L1", "role": "ops", "status": "ok"},
    )
    _write_json(
        root / "d" / "DONE.json",
        {"conversation_id": "c-d", "status": "failed"},
    )
    _write_json(
        root / "e" / "DONE.json",
        {"conversation_id": "c-e", "status": "blocked"},
    )
    (root / "f" / "DONE.json").parent.mkdir(parents=True, exist_ok=True)
    (root / "f" / "DONE.json").write_bytes(b"\xff\xfe")
    (root / "g" / "DONE.json").parent.mkdir(parents=True, exist_ok=True)
    (root / "g" / "DONE.json").write_bytes(b"[not-object]")
    (root / "other.txt").write_text("ignore", encoding="utf-8")
    (root / "a" / "notes.json").write_text("{}", encoding="utf-8")

    res = scan_done_manifests(root, force_python=True)
    assert res["ok"] is True
    assert res["op"] == "scan_done_manifests"
    assert res["total_scanned"] == 7
    assert res["completed_count"] == 3
    assert res["failed_count"] == 2
    assert res["corrupt_count"] == 2
    assert res["ignored_sidecars"] == 2

    names = [m["file_name"] for m in res["manifests"]]
    assert names == sorted(names)
    by_name = {m["file_name"]: m for m in res["manifests"]}
    assert by_name["a/DONE.json"]["bom_stripped"] is True
    assert by_name["b/nested/done.json"]["status"] == "DONE"
    assert by_name["f/DONE.json"]["parse_error"] == "invalid_utf8"
    assert by_name["g/DONE.json"]["parse_error"] == "invalid_json"


def test_missing_directory_error_handling(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist"

    cards_res = scan_shift_cards(missing, force_python=True)
    assert cards_res["ok"] is False
    assert cards_res["error_code"] == "DIR_NOT_FOUND"
    assert cards_res["op"] == "scan_shift_cards"
    assert cards_res["total_scanned"] == 0
    assert cards_res["cards"] == []

    done_res = scan_done_manifests(missing, force_python=True)
    assert done_res["ok"] is False
    assert done_res["error_code"] == "DIR_NOT_FOUND"
    assert done_res["op"] == "scan_done_manifests"
    assert done_res["total_scanned"] == 0
    assert done_res["manifests"] == []


def test_env_disable_and_missing_binary_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shifts = tmp_path / "shifts"
    shifts.mkdir()
    _write_json(shifts / "card.json", {"conversation_id": "c1", "status": "active"})

    monkeypatch.setenv("FRACTALPUS_SHIFT_CARD_SCAN_S0_DISABLE", "1")
    res_disabled = scan_shift_cards(shifts)
    assert res_disabled["ok"] is True
    assert res_disabled["backend"] == "python_fallback"
    assert res_disabled["used_native"] is False
    assert res_disabled["fallback_reason"] == "disabled_by_env"

    monkeypatch.delenv("FRACTALPUS_SHIFT_CARD_SCAN_S0_DISABLE", raising=False)
    monkeypatch.setenv("FRACTALPUS_SHIFT_CARD_SCAN_S0_BIN", str(tmp_path / "missing_bin.exe"))
    res_missing = scan_shift_cards(shifts)
    assert res_missing["ok"] is True
    assert res_missing["backend"] == "python_fallback"
    assert res_missing["used_native"] is False
    assert res_missing["fallback_reason"] == "native_binary_not_found"


@pytest.mark.skipif(
    resolve_shift_card_scan_s0_binary(repo_root=REPO_ROOT) is None,
    reason="native shift_card_scan_s0 binary not built",
)
def test_native_vs_python_parity(tmp_path: Path) -> None:
    shifts = tmp_path / "shifts"
    done_dir = tmp_path / "done"
    _populate_mixed_shifts(shifts, done_dir, count=200)
    (shifts / "bad_utf8.json").write_bytes(_BOM + b"\xff\xfe")
    (shifts / "non_obj.json").write_bytes(b"[1, 2]")

    py_cards = scan_shift_cards(shifts, done_dir=done_dir, force_python=True)
    native_cards = scan_shift_cards(shifts, done_dir=done_dir, force_python=False)
    assert native_cards["backend"] == "native_blood_s0"
    assert native_cards["used_native"] is True
    assert native_cards["fallback_reason"] is None

    for key in (
        "ok",
        "op",
        "total_scanned",
        "active_count",
        "retired_count",
        "stale_count",
        "corrupt_count",
        "ignored_sidecars",
        "cards",
    ):
        assert native_cards[key] == py_cards[key], (
            f"Shift card parity mismatch on {key}"
        )

    runs = tmp_path / "runs"
    _write_json(
        runs / "one" / "DONE.json",
        {"conversation_id": "c1", "slot": "s1", "level": "L3", "role": "dev", "status": "completed"},
        boms=1,
    )
    _write_json(runs / "two" / "done.json", {"conversation_id": "c2", "status": "failed"})
    (runs / "three" / "DONE.json").parent.mkdir(parents=True, exist_ok=True)
    (runs / "three" / "DONE.json").write_bytes(b"{corrupt")
    (runs / "ignored.txt").write_text("x", encoding="utf-8")

    py_done = scan_done_manifests(runs, force_python=True)
    native_done = scan_done_manifests(runs, force_python=False)
    assert native_done["backend"] == "native_blood_s0"
    assert native_done["used_native"] is True
    assert native_done["fallback_reason"] is None

    for key in (
        "ok",
        "op",
        "total_scanned",
        "completed_count",
        "failed_count",
        "corrupt_count",
        "ignored_sidecars",
        "manifests",
    ):
        assert native_done[key] == py_done[key], (
            f"DONE manifest parity mismatch on {key}"
        )


def test_bus_registry_live_entrypoint(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify cellular BUS_COMMAND_SPEC discovery and live CLI dispatch."""
    import argparse

    from fractalpus.bus import get_bus_command_registry, register_all_bus_commands

    registry = get_bus_command_registry()
    assert "scan-shift-cards" in registry

    parser = argparse.ArgumentParser(prog="bus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    registered = register_all_bus_commands(subparsers)
    assert "scan-shift-cards" in registered

    shifts = tmp_path / "shifts"
    done_dir = tmp_path / "done"
    shifts.mkdir()
    done_dir.mkdir()
    _write_json(
        shifts / "c1.json",
        {"conversation_id": "cid-1", "slot": "L3-a", "level": "L3", "role": "builder", "status": "active"},
    )
    _write_json(done_dir / "cid-1" / "DONE.json", {"conversation_id": "cid-1", "status": "completed"})

    args_cards = parser.parse_args(
        ["scan-shift-cards", "--dir", str(shifts), "--done-dir", str(done_dir), "--backend", "python", "--json"]
    )
    rc_cards = args_cards.func(args_cards)
    assert rc_cards == 0
    payload_cards = json.loads(capsys.readouterr().out)
    assert payload_cards["ok"] is True
    assert payload_cards["op"] == "scan_shift_cards"
    assert payload_cards["total_scanned"] == 1
    assert payload_cards["active_count"] == 1
    assert payload_cards["cards"][0]["done_present"] is True

    args_done = parser.parse_args(
        ["scan-shift-cards", "--dir", str(done_dir), "--mode", "done", "--backend", "python", "--json"]
    )
    rc_done = args_done.func(args_done)
    assert rc_done == 0
    payload_done = json.loads(capsys.readouterr().out)
    assert payload_done["ok"] is True
    assert payload_done["op"] == "scan_done_manifests"
    assert payload_done["total_scanned"] == 1
    assert payload_done["completed_count"] == 1
