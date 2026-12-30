"""Real behavioral tests for the Blood S0 WAL Motif Miner bridge and CLI cell."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands
from fractalpus.smartscripts.blood_motif_bridge import (
    BACKEND_BLOOD,
    BACKEND_PYTHON,
    CANDIDATE_SCHEMA_VERSION,
    ENV_BIN_OVERRIDE,
    benchmark_wal_miner,
    extract_graduation_candidates,
    mine_wal_motifs,
    miner_status,
    resolve_wal_motif_miner_binary,
)


def _write_jsonl(path: Path, records: list[dict[str, object]], mode: str = "w") -> bytes:
    payload = "".join(json.dumps(rec) + "\n" for rec in records).encode("utf-8")
    with path.open(mode + "b") as fh:
        fh.write(payload)
    return payload


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def test_incremental_byte_offset_resumption(tmp_path: Path) -> None:
    wal = tmp_path / "trajectory_wal.jsonl"
    ckpt = tmp_path / "checkpoint.json"

    batch1 = [
        {"tool": "read_file"},
        {"tool": "edit_file"},
        {"tool": "pytest"},
        {"tool": "read_file"},
        {"tool": "edit_file"},
        {"tool": "pytest"},
    ]
    raw1 = _write_jsonl(wal, batch1, mode="w")

    r1 = mine_wal_motifs(wal, checkpoint_path=ckpt, min_support=2, force_python=True)
    assert r1["ok"] is True
    assert r1["backend"] == BACKEND_PYTHON
    assert r1["start_offset"] == 0
    assert r1["bytes_scanned"] == len(raw1)
    assert r1["next_offset"] == len(raw1)
    assert r1["lines_scanned"] == len(batch1)
    assert r1["motif_count"] >= 3

    # Re-run with no new bytes -> delta scan must be 0 bytes / 0 lines.
    r_idle = mine_wal_motifs(wal, checkpoint_path=ckpt, min_support=2, force_python=True)
    assert r_idle["start_offset"] == len(raw1)
    assert r_idle["next_offset"] == len(raw1)
    assert r_idle["bytes_scanned"] == 0
    assert r_idle["lines_scanned"] == 0
    assert r_idle["motifs"] == []

    # Append new batch -> only delta bytes should be scanned.
    batch2 = [
        {"action": "git_status"},
        {"step": "git_diff"},
        {"action": "git_status"},
        {"step": "git_diff"},
    ]
    raw2 = _write_jsonl(wal, batch2, mode="a")

    r2 = mine_wal_motifs(wal, checkpoint_path=ckpt, min_support=2, force_python=True)
    assert r2["start_offset"] == len(raw1)
    assert r2["bytes_scanned"] == len(raw2)
    assert r2["next_offset"] == len(raw1) + len(raw2)
    assert r2["lines_scanned"] == len(batch2)
    assert any(m["key"] == "git_status -> git_diff" and m["count"] == 2 for m in r2["motifs"])


def test_partial_trailing_line_not_consumed_prematurely(tmp_path: Path) -> None:
    wal = tmp_path / "partial.jsonl"
    ckpt = tmp_path / "partial.ckpt.json"

    complete = _write_jsonl(wal, [{"tool": "a"}, {"tool": "b"}, {"tool": "a"}, {"tool": "b"}])
    partial = b'{"tool": "c"'
    with wal.open("ab") as fh:
        fh.write(partial)

    r1 = mine_wal_motifs(wal, checkpoint_path=ckpt, min_support=2, force_python=True)
    assert r1["bytes_scanned"] == len(complete)
    assert r1["next_offset"] == len(complete)
    assert r1["lines_scanned"] == 4

    # Finish the partial line and append a newline.
    tail = b'}\n{"tool": "d"}\n'
    with wal.open("ab") as fh:
        fh.write(tail)

    r2 = mine_wal_motifs(wal, checkpoint_path=ckpt, min_support=1, force_python=True)
    assert r2["start_offset"] == len(complete)
    assert r2["bytes_scanned"] == len(partial) + len(tail)
    assert r2["lines_scanned"] == 2
    assert r2["next_offset"] == len(complete) + len(partial) + len(tail)


def test_truncation_resets_offset_to_zero(tmp_path: Path) -> None:
    wal = tmp_path / "rotated.jsonl"
    ckpt = tmp_path / "rotated.ckpt.json"

    _write_jsonl(wal, [{"tool": "read_file"} for _ in range(10)], mode="w")
    r1 = mine_wal_motifs(wal, checkpoint_path=ckpt, force_python=True)
    assert r1["next_offset"] > 0

    raw_small = _write_jsonl(wal, [{"tool": "lint"}, {"tool": "test"}], mode="w")
    r2 = mine_wal_motifs(wal, checkpoint_path=ckpt, min_support=1, force_python=True)
    assert r2["truncated_reset"] is True
    assert r2["start_offset"] == 0
    assert r2["bytes_scanned"] == len(raw_small)
    assert r2["lines_scanned"] == 2


def test_motif_ranking_and_graduation_candidate_payload(tmp_path: Path) -> None:
    wal = tmp_path / "rank.jsonl"
    ckpt = tmp_path / "rank.ckpt.json"

    records = [
        {"tool": "read"}, {"tool": "edit"}, {"tool": "test"},
        {"tool": "read"}, {"tool": "edit"}, {"tool": "test"},
        {"tool": "read"}, {"tool": "edit"}, {"tool": "test"},
        {"tool": "lint"}, {"tool": "fmt"},
        {"tool": "lint"}, {"tool": "fmt"},
    ]
    _write_jsonl(wal, records)

    bundle = extract_graduation_candidates(
        wal,
        checkpoint_path=ckpt,
        min_ngram=2,
        max_ngram=3,
        min_support=2,
        force_python=True,
    )
    assert bundle["schema_version"] == CANDIDATE_SCHEMA_VERSION
    assert bundle["candidate_count"] > 0
    top_cand = bundle["graduation_candidates"][0]
    assert top_cand["support"] == 3
    assert top_cand["target"] == "smartscript_crystallizer"
    assert top_cand["depot_compatible"] is True
    assert top_cand["manifest_stub"]["schema"] == "smartscripts.v2"
    assert len(top_cand["manifest_stub"]["steps"]) == top_cand["length"]
    assert top_cand["estimated_total_steps_saved"] == top_cand["estimated_steps_saved_per_run"] * 3

    # Verify motifs are ranked descending by count, then length.
    supports = [c["support"] for c in bundle["graduation_candidates"]]
    assert supports == sorted(supports, reverse=True)


def test_sub_10ms_performance_on_synthetic_wal(tmp_path: Path) -> None:
    wal = tmp_path / "perf.jsonl"
    pattern = [{"tool": "read"}, {"tool": "patch"}, {"tool": "test"}, {"tool": "status"}]
    _write_jsonl(wal, pattern * 50)  # 200 lines

    bench = benchmark_wal_miner(wal, iterations=5, force_python=True)
    assert bench["ok"] is True
    assert bench["lines_scanned"] == 200
    assert bench["median_ms"] < 10.0
    assert bench["sub_10ms"] is True


def test_fallback_when_env_override_binary_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wal = tmp_path / "fb.jsonl"
    _write_jsonl(wal, [{"tool": "a"}, {"tool": "b"}, {"tool": "a"}, {"tool": "b"}])
    missing = tmp_path / "does_not_exist_wal_motif_miner.exe"
    monkeypatch.setenv(ENV_BIN_OVERRIDE, str(missing))

    bin_path, reason = resolve_wal_motif_miner_binary()
    assert bin_path is None
    assert reason.startswith("env_override_missing:")

    res = mine_wal_motifs(wal, persist_checkpoint=False)
    assert res["backend"] == BACKEND_PYTHON
    assert res["fallback_reason"] is not None
    assert res["motif_count"] >= 1


def test_commands_registry_live_dispatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commands = discover_commands()
    spec = commands.get("wal-miner")
    assert spec is not None
    assert spec.register_parser is not None

    wal = tmp_path / "reg_wal.jsonl"
    ckpt = tmp_path / "reg_wal.ckpt.json"
    _write_jsonl(
        wal,
        [
            {"tool": "scan"}, {"tool": "patch"},
            {"tool": "scan"}, {"tool": "patch"},
        ],
    )

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)
    ns = parser.parse_args(
        ["wal-miner", "mine", "--wal", str(wal), "--checkpoint", str(ckpt), "--force-python", "--json"]
    )
    rc = ns.func(ns)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["lines_scanned"] == 4
    assert payload["motif_count"] >= 1


def test_cli_live_entrypoints(tmp_path: Path) -> None:
    wal = tmp_path / "cli_wal.jsonl"
    ckpt = tmp_path / "cli_wal.ckpt.json"
    _write_jsonl(
        wal,
        [
            {"tool": "open"}, {"tool": "edit"}, {"tool": "verify"},
            {"tool": "open"}, {"tool": "edit"}, {"tool": "verify"},
        ],
    )

    p_status = _run_cli("wal-miner", "status", "--wal", str(wal), "--checkpoint", str(ckpt), "--json")
    assert p_status.returncode == 0, p_status.stderr
    status_data = json.loads(p_status.stdout)
    assert status_data["wal_exists"] is True
    assert status_data["pending_bytes"] == wal.stat().st_size

    p_mine = _run_cli("wal-miner", "mine", "--wal", str(wal), "--checkpoint", str(ckpt), "--json")
    assert p_mine.returncode == 0, p_mine.stderr
    mine_data = json.loads(p_mine.stdout)
    assert mine_data["ok"] is True
    assert mine_data["lines_scanned"] == 6
    assert mine_data["motif_count"] >= 3

    p_cand = _run_cli(
        "wal-miner", "candidates", "--wal", str(wal), "--checkpoint", str(ckpt),
        "--reset-offset", "--json",
    )
    assert p_cand.returncode == 0, p_cand.stderr
    cand_data = json.loads(p_cand.stdout)
    assert cand_data["candidate_count"] >= 3

    p_bench = _run_cli(
        "wal-miner", "benchmark", "--wal", str(wal), "--iterations", "3", "--json",
    )
    assert p_bench.returncode == 0, p_bench.stderr
    bench_data = json.loads(p_bench.stdout)
    assert bench_data["iterations"] == 3
    assert bench_data["lines_scanned"] == 6


def test_native_blood_backend_when_available(tmp_path: Path) -> None:
    bin_path, _ = resolve_wal_motif_miner_binary()
    if bin_path is None:
        pytest.skip("native wal_motif_miner binary not built yet")

    wal = tmp_path / "native_wal.jsonl"
    ckpt = tmp_path / "native_wal.ckpt.json"
    raw = _write_jsonl(
        wal,
        [
            {"tool": "read"}, {"tool": "write"}, {"tool": "test"},
            {"tool": "read"}, {"tool": "write"}, {"tool": "test"},
        ],
    )
    st = miner_status(wal, checkpoint_path=ckpt)
    assert st["native_binary_available"] is True

    res = mine_wal_motifs(wal, checkpoint_path=ckpt, min_support=2)
    assert res["backend"] == BACKEND_BLOOD
    assert res["bytes_scanned"] == len(raw)
    assert res["next_offset"] == len(raw)
    assert res["motif_count"] >= 1
