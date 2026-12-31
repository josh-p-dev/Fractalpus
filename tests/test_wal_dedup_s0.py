"""Behavioral, parity, and CLI tests for wal_dedup_s0 bridge."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.smartscripts.native_wal_dedup_bridge import (
    compute_wal_digest,
    dedup_and_verify_wal_events,
    dedup_and_verify_wal_file,
    main,
    resolve_wal_dedup_s0_binary,
)


def test_dedup_preserves_first_seen_order() -> None:
    events = [
        {"event_id": "b", "payload": "two", "digest": compute_wal_digest("b", "two")},
        {"event_id": "a", "payload": "one", "digest": compute_wal_digest("a", "one")},
        {"event_id": "b", "payload": "two", "digest": compute_wal_digest("b", "two")},
        {"event_id": "c", "payload": "three"},
    ]
    res = dedup_and_verify_wal_events(events, prefer_native=False)
    assert res["ok"] is True
    assert res["valid"] is True
    assert res["total_input"] == 4
    assert res["unique_count"] == 3
    assert res["duplicates_removed"] == 1
    assert [e["event_id"] for e in res["events"]] == ["b", "a", "c"]


def test_detects_tampered_digest_and_conflict() -> None:
    events = [
        {"event_id": "e1", "payload": "alpha", "digest": compute_wal_digest("e1", "alpha")},
        {"event_id": "e1", "payload": "beta", "digest": compute_wal_digest("e1", "beta")},
        {"event_id": "e2", "payload": "gamma", "digest": "0000000000000000"},
    ]
    res = dedup_and_verify_wal_events(events, prefer_native=False)
    assert res["ok"] is True
    assert res["valid"] is False
    assert res["conflict_count"] == 1
    assert res["mismatch_count"] == 1
    assert res["unique_count"] == 1


def test_detects_malformed_entries() -> None:
    events = [
        {"event_id": "", "payload": "bad"},
        "not-a-dict",
        {"event_id": "ok1", "payload": "good"},
    ]
    res = dedup_and_verify_wal_events(events, prefer_native=False)
    assert res["ok"] is True
    assert res["valid"] is False
    assert res["malformed_count"] == 2
    assert res["unique_count"] == 1


def test_dedup_file_jsonl_and_json_array(tmp_path: Path) -> None:
    d1 = compute_wal_digest("x1", "v1")
    arr_file = tmp_path / "wal.json"
    arr_file.write_text(
        json.dumps([{"event_id": "x1", "payload": "v1", "digest": d1}]),
        encoding="utf-8",
    )
    res_arr = dedup_and_verify_wal_file(arr_file, prefer_native=False)
    assert res_arr["valid"] is True
    assert res_arr["unique_count"] == 1

    jsonl_file = tmp_path / "wal.jsonl"
    jsonl_file.write_text(
        json.dumps({"event_id": "x1", "payload": "v1", "digest": d1})
        + "\n"
        + json.dumps({"event_id": "x1", "payload": "v1", "digest": d1})
        + "\n",
        encoding="utf-8",
    )
    res_jsonl = dedup_and_verify_wal_file(jsonl_file, prefer_native=False)
    assert res_jsonl["valid"] is True
    assert res_jsonl["duplicates_removed"] == 1


def test_native_vs_fallback_parity() -> None:
    events = [
        {"event_id": "p1", "payload": "hello", "digest": compute_wal_digest("p1", "hello")},
        {"event_id": "p1", "payload": "hello", "digest": compute_wal_digest("p1", "hello")},
    ]
    fallback = dedup_and_verify_wal_events(events, prefer_native=False)
    binary = resolve_wal_dedup_s0_binary()
    if binary is None:
        assert fallback["used_native"] is False
        assert fallback["valid"] is True
    else:
        native = dedup_and_verify_wal_events(events, prefer_native=True, native_bin=binary)
        assert native["used_native"] is True
        assert native["valid"] == fallback["valid"]
        assert native["unique_count"] == fallback["unique_count"]
        assert native["duplicates_removed"] == fallback["duplicates_removed"]
        assert native["events"] == fallback["events"]


def test_cli_live_entrypoint(tmp_path: Path, capsys) -> None:
    assert main(["--version"]) == 0
    out_ver = capsys.readouterr().out
    assert "wal_dedup_s0" in out_ver

    assert main(["--self-test", "--no-native"]) == 0
    out_st = json.loads(capsys.readouterr().out)
    assert out_st["ok"] is True
    assert out_st["valid"] is True

    wal_file = tmp_path / "events.json"
    wal_file.write_text(
        json.dumps([{"event_id": "k1", "payload": "v1", "digest": compute_wal_digest("k1", "v1")}]),
        encoding="utf-8",
    )
    assert main(["--input", str(wal_file), "--no-native"]) == 0
    out_in = json.loads(capsys.readouterr().out)
    assert out_in["unique_count"] == 1


def test_smartscripts_cli_wal_dedup_live(tmp_path: Path, capsys) -> None:
    from fractalpus.smartscripts.__main__ import main as ss_main

    d1 = compute_wal_digest("s1", "payload")
    wal_file = tmp_path / "ss_wal.jsonl"
    wal_file.write_text(
        json.dumps({"event_id": "s1", "payload": "payload", "digest": d1})
        + "\n"
        + json.dumps({"event_id": "s1", "payload": "payload", "digest": d1})
        + "\n",
        encoding="utf-8",
    )
    rc = ss_main(["wal-dedup", "--input", str(wal_file), "--no-native", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["valid"] is True
    assert out["unique_count"] == 1
    assert out["duplicates_removed"] == 1

