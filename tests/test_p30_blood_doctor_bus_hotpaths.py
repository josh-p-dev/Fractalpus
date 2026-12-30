"""Behavioral tests for P30 Blood S0 fast-paths in doctor and bus modules."""
from __future__ import annotations

import argparse
import pathlib
import time

from fractalpus.bus.directory import (
    find_bus_status_fast_binary as find_dir_binary,
)
from fractalpus.bus.directory import list_bus_directory
from fractalpus.bus.retire import (
    find_bus_status_fast_binary,
    parse_batch_cids,
    parse_batch_cids_fast,
    resolve_retire_targets_fast,
)
from fractalpus.doctor import (
    find_cli_doctor_fast_binary,
    run_doctor_preflight_fast,
)


def _missing_binary(tmp_path: pathlib.Path) -> pathlib.Path:
    return tmp_path / "does_not_exist_native_bin.exe"


def test_doctor_preflight_fast_python_fallback(tmp_path: pathlib.Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".ops").mkdir()
    (tmp_path / ".ops" / "CURRENT.md").write_text("# current\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")

    res = run_doctor_preflight_fast(tmp_path, binary_path=_missing_binary(tmp_path))
    assert res["ok"] is True
    assert res["used_native"] is False
    assert res["engine"] == "python_fallback"
    assert res["has_git"] is True
    assert res["has_ops"] is True
    assert res["has_current_md"] is True
    assert res["has_mission_json"] is False
    assert res["has_config"] is False
    assert res["has_pyproject"] is True


def test_doctor_preflight_fast_native_parity_if_present(tmp_path: pathlib.Path) -> None:
    bin_path = find_cli_doctor_fast_binary()
    if bin_path is None:
        assert find_cli_doctor_fast_binary(tmp_path) is None
        return

    (tmp_path / ".ops").mkdir()
    (tmp_path / "fractalpus.config.json").write_text("{}", encoding="utf-8")
    py_res = run_doctor_preflight_fast(tmp_path, binary_path=_missing_binary(tmp_path))
    nat_res = run_doctor_preflight_fast(tmp_path, binary_path=bin_path)
    assert nat_res["ok"] is True
    assert nat_res["used_native"] is True
    assert nat_res["engine"] == "blood_s0"
    assert nat_res["binary_path"] == str(bin_path)
    for key in (
        "has_git",
        "has_ops",
        "has_current_md",
        "has_mission_json",
        "has_config_json",
        "has_pyproject_toml",
    ):
        if key in nat_res:
            assert nat_res[key] == py_res[key]


def test_parse_batch_cids_fast_fallback_and_empty(tmp_path: pathlib.Path) -> None:
    assert parse_batch_cids_fast(None, binary_path=_missing_binary(tmp_path)) == ([], False)
    assert parse_batch_cids_fast([], binary_path=_missing_binary(tmp_path)) == ([], False)
    assert parse_batch_cids_fast(["  ", ","], binary_path=_missing_binary(tmp_path)) == ([], False)

    raw = ["cid-a, cid-b", "cid-b,cid-c", "cid-a"]
    cids, used_native = parse_batch_cids_fast(raw, binary_path=_missing_binary(tmp_path))
    assert used_native is False
    assert cids == parse_batch_cids(raw)
    assert cids == ["cid-a", "cid-b", "cid-c"]


def test_parse_batch_cids_fast_native_parity_if_present(tmp_path: pathlib.Path) -> None:
    bin_path = find_bus_status_fast_binary()
    if bin_path is None:
        assert find_bus_status_fast_binary(tmp_path) is None
        return

    raw = ["cid-1,cid-2", "cid-2,cid-3,cid-1"]
    py_cids, py_native = parse_batch_cids_fast(raw, binary_path=_missing_binary(tmp_path))
    nat_cids, nat_native = parse_batch_cids_fast(raw, binary_path=bin_path)
    assert py_native is False
    assert nat_native is True
    assert nat_cids == py_cids


def test_resolve_retire_targets_fast_batch_and_non_batch(tmp_path: pathlib.Path) -> None:
    batch_args = argparse.Namespace(
        cid=None,
        cids=["cid-1,cid-2", "cid-2,cid-3"],
        all_done=False,
        slot=None,
        wave=None,
    )
    res = resolve_retire_targets_fast(batch_args, binary_path=_missing_binary(tmp_path))
    assert res["ok"] is True
    assert res["mode"] == "batch"
    assert res["used_native"] is False
    assert res["engine"] == "python_fallback"
    assert res["cids"] == ["cid-1", "cid-2", "cid-3"]

    single_args = argparse.Namespace(
        cid="cid-single",
        cids=None,
        all_done=False,
        slot=None,
        wave=None,
    )
    single_res = resolve_retire_targets_fast(single_args, binary_path=_missing_binary(tmp_path))
    assert single_res["used_native"] is False
    assert single_res["engine"] == "python_fallback"


def test_list_bus_directory_fallback_and_missing(tmp_path: pathlib.Path) -> None:
    missing_dir = tmp_path / "no_such_shifts"
    missing_res = list_bus_directory(missing_dir, binary_path=_missing_binary(tmp_path))
    assert missing_res["ok"] is True
    assert missing_res["used_native"] is False
    assert missing_res["engine"] == "python_fallback"
    assert missing_res["exists"] is False
    assert missing_res["entries"] == []
    assert missing_res["count"] == 0

    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    (shifts_dir / "l1-beta.json").write_text("{}", encoding="utf-8")
    (shifts_dir / "l0-alpha.json").write_text("{}", encoding="utf-8")
    (shifts_dir / "DONE.json").write_text("{}", encoding="utf-8")
    (shifts_dir / ".hidden.tmp.json").write_text("{}", encoding="utf-8")
    (shifts_dir / "notes.txt").write_text("hi", encoding="utf-8")

    res = list_bus_directory(shifts_dir, binary_path=_missing_binary(tmp_path))
    assert res["ok"] is True
    assert res["used_native"] is False
    assert res["engine"] == "python_fallback"
    assert res["exists"] is True
    assert res["entries"] == ["l0-alpha.json", "l1-beta.json"]
    assert res["count"] == 2

    bin_path = find_dir_binary()
    if bin_path is not None:
        nat_res = list_bus_directory(shifts_dir, binary_path=bin_path)
        assert nat_res["ok"] is True
        assert nat_res["used_native"] is True
        assert nat_res["engine"] == "blood_s0"
        if "entries" in nat_res:
            assert nat_res["entries"] == res["entries"]


def test_hotpath_latency_measurement(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    for idx in range(5):
        (shifts_dir / f"card-{idx}.json").write_text("{}", encoding="utf-8")

    t0 = time.perf_counter()
    py_doc = run_doctor_preflight_fast(tmp_path, binary_path=_missing_binary(tmp_path))
    py_dir = list_bus_directory(shifts_dir, binary_path=_missing_binary(tmp_path))
    py_cids, _ = parse_batch_cids_fast(
        ["a,b", "b,c", "d"],
        binary_path=_missing_binary(tmp_path),
    )
    py_ms = (time.perf_counter() - t0) * 1000.0
    assert py_doc["ok"] is True
    assert py_dir["ok"] is True
    assert py_cids == ["a", "b", "c", "d"]
    assert py_ms >= 0.0

    doc_bin = find_cli_doctor_fast_binary()
    bus_bin = find_bus_status_fast_binary()
    if doc_bin is not None or bus_bin is not None:
        t1 = time.perf_counter()
        nat_doc = run_doctor_preflight_fast(tmp_path, binary_path=doc_bin)
        nat_dir = list_bus_directory(shifts_dir, binary_path=bus_bin)
        nat_cids, _ = parse_batch_cids_fast(["a,b", "b,c", "d"], binary_path=bus_bin)
        nat_ms = (time.perf_counter() - t1) * 1000.0
        assert nat_doc["ok"] is True
        assert nat_dir["ok"] is True
        assert nat_cids == ["a", "b", "c", "d"]
        assert nat_ms >= 0.0
