"""Behavioral & replay-parity tests for WN4-01 Native Work Market Portal."""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from fractalpus.board_cells.native_work_market_portal import (
    EVENT_BID_SUBMITTED,
    EVENT_HEAD_SHA_VERIFIED,
    EVENT_LEASE_EXPIRED_REQUEUED,
    EVENT_LEASE_GRANTED,
    EVENT_LEASE_HEARTBEAT,
    EVENT_MERGED,
    EVENT_TASK_POSTED,
    EVENT_TYPES,
    GENESIS_PREV_HASH,
    WorkMarketEngine,
    WorkMarketError,
    check_glob_overlap_portal,
    compute_event_hash,
    dispatch_native_board_ship,
    normalize_glob_list,
    read_events,
    replay_events,
    replay_log,
    run_board_ship_portal,
    verify_chain,
    verify_log_chain,
)
from fractalpus.commands import get_command_spec
from fractalpus.commands.work_market_cmd import register_parser


def _make_native_shim(tmp_path: Path, name: str, script_body: str) -> Path:
    """Create a real executable shim honoring ``FRACTALPUS_NATIVE_BIN``."""
    py_script = tmp_path / f"{name}.py"
    py_script.write_text(script_body, encoding="utf-8")
    if os.name == "nt":
        wrapper = tmp_path / f"{name}.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n',
            encoding="utf-8",
        )
        return wrapper
    wrapper = tmp_path / name
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{py_script}" "$@"\n', encoding="utf-8"
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC)
    return wrapper


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict]:
    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command")
    register_parser(sub)
    args = parser.parse_args(argv)
    rc = int(args.func(args))
    out = capsys.readouterr().out.strip()
    return rc, json.loads(out)


def test_full_seven_event_lifecycle_and_hash_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    log_path = tmp_path / "events.jsonl"
    engine = WorkMarketEngine(log_path)

    e1 = engine.post_task(
        "t1",
        "Implement portal",
        ["fractalpus/board_cells/a.py"],
        now="2026-12-27T10:00:00Z",
    )
    assert e1["event_type"] == EVENT_TASK_POSTED
    assert e1["prev_hash"] == GENESIS_PREV_HASH

    e2 = engine.submit_bid("t1", "w1", 9.5, now="2026-12-27T10:00:05Z")
    assert e2["event_type"] == EVENT_BID_SUBMITTED

    e3 = engine.claim_task("t1", "w1", ttl_seconds=60, now="2026-12-27T10:00:10Z")
    assert e3["event_type"] == EVENT_LEASE_GRANTED
    tok1 = e3["fencing_token"]
    assert tok1 == 1

    e4 = engine.heartbeat_lease(
        "t1", fencing_token=tok1, ttl_seconds=60, now="2026-12-27T10:00:30Z"
    )
    assert e4["event_type"] == EVENT_LEASE_HEARTBEAT

    reaped = engine.reap_expired_leases(now="2026-12-27T10:05:00Z")
    assert len(reaped) == 1
    assert reaped[0]["event_type"] == EVENT_LEASE_EXPIRED_REQUEUED

    e6 = engine.claim_task("t1", "w2", ttl_seconds=120, now="2026-12-27T10:05:05Z")
    tok2 = e6["fencing_token"]
    assert tok2 == 2

    sha = "a1b2c3d4e5f60718293a"
    e7 = engine.verify_head_sha_gate(
        "t1",
        sha,
        sha,
        fencing_token=tok2,
        verifier_id="verifier-1",
        now="2026-12-27T10:05:20Z",
    )
    assert e7["event_type"] == EVENT_HEAD_SHA_VERIFIED

    e8 = engine.merge_task("t1", sha, fencing_token=tok2, now="2026-12-27T10:05:30Z")
    assert e8["event_type"] == EVENT_MERGED

    events = read_events(log_path, verify=True)
    seen_types = {e["event_type"] for e in events}
    assert seen_types == set(EVENT_TYPES)

    check = verify_log_chain(log_path)
    assert check["ok"] is True
    assert check["event_count"] == len(events)
    assert check["head_seq"] == len(events)


def test_hash_chain_tamper_detection_payload_timestamp_hash(tmp_path: Path) -> None:
    log_path = tmp_path / "events.jsonl"
    engine = WorkMarketEngine(log_path)
    engine.post_task("t1", "First", ["src/a.py"], now="2026-12-27T10:00:00Z")
    engine.submit_bid("t1", "w1", 5.0, now="2026-12-27T10:00:05Z")
    original = read_events(log_path)

    # Mutate payload
    bad_payload = json.loads(json.dumps(original))
    bad_payload[0]["payload"]["title"] = "Tampered!"
    res_payload = verify_chain(bad_payload)
    assert res_payload["ok"] is False
    assert any(err["reason"] == "EVENT_HASH_MISMATCH" for err in res_payload["errors"])

    # Mutate timestamp_utc
    bad_ts = json.loads(json.dumps(original))
    bad_ts[1]["timestamp_utc"] = "2026-12-27T11:00:00Z"
    res_ts = verify_chain(bad_ts)
    assert res_ts["ok"] is False
    assert any(err["reason"] == "EVENT_HASH_MISMATCH" for err in res_ts["errors"])

    # Mutate event_hash directly
    bad_hash = json.loads(json.dumps(original))
    bad_hash[0]["event_hash"] = "f" * 64
    res_hash = verify_chain(bad_hash)
    assert res_hash["ok"] is False
    reasons = {err["reason"] for err in res_hash["errors"]}
    assert "EVENT_HASH_MISMATCH" in reasons
    assert "BROKEN_PREV_HASH" in reasons


def test_hash_chain_sequence_gap_duplicate_genesis_and_malformed_jsonl(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "events.jsonl"
    engine = WorkMarketEngine(log_path)
    engine.post_task("t1", "First", ["src/a.py"], now="2026-12-27T10:00:00Z")
    engine.submit_bid("t1", "w1", 1.0, now="2026-12-27T10:00:01Z")
    original = read_events(log_path)

    # Sequence gap
    gap = json.loads(json.dumps(original))
    gap[1]["seq"] = 3
    gap[1]["event_hash"] = compute_event_hash(gap[1])
    res_gap = verify_chain(gap)
    assert res_gap["ok"] is False
    assert any(err["reason"] == "SEQUENCE_MISMATCH" for err in res_gap["errors"])

    # Duplicate seq
    dup = json.loads(json.dumps(original))
    dup[1]["seq"] = 1
    dup[1]["event_hash"] = compute_event_hash(dup[1])
    res_dup = verify_chain(dup)
    assert res_dup["ok"] is False
    assert any(err["reason"] == "SEQUENCE_MISMATCH" for err in res_dup["errors"])

    # Non-genesis prev_hash on seq 1
    bad_genesis = json.loads(json.dumps(original))
    bad_genesis[0]["prev_hash"] = "a" * 64
    bad_genesis[0]["event_hash"] = compute_event_hash(bad_genesis[0])
    res_gen = verify_chain(bad_genesis)
    assert res_gen["ok"] is False
    assert any(err["reason"] == "BROKEN_PREV_HASH" for err in res_gen["errors"])

    # Malformed JSONL file
    bad_file = tmp_path / "malformed.jsonl"
    bad_file.write_text('{"valid": true}\n{not-json\n[1,2,3]\n', encoding="utf-8")
    res_file = verify_log_chain(bad_file)
    assert res_file["ok"] is False
    reasons = {err["reason"] for err in res_file["errors"]}
    assert "INVALID_JSON" in reasons
    assert "NON_OBJECT_LINE" in reasons
    with pytest.raises(WorkMarketError) as exc_info:
        read_events(bad_file)
    assert exc_info.value.reason_code == "MALFORMED_JSONL"


def test_owned_globs_normalization_and_rejections() -> None:
    normalized = normalize_glob_list(
        [r".\src\\pkg\file.py", "src/pkg/file.py", "docs//**/*.md"]
    )
    assert normalized == ["src/pkg/file.py", "docs/**/*.md"]

    with pytest.raises(WorkMarketError) as abs_posix:
        normalize_glob_list(["/etc/passwd"])
    assert abs_posix.value.reason_code == "INVALID_OWNED_GLOB"

    with pytest.raises(WorkMarketError) as abs_win:
        normalize_glob_list([r"C:\Windows\System32\drivers"])
    assert abs_win.value.reason_code == "INVALID_OWNED_GLOB"

    with pytest.raises(WorkMarketError) as traversal:
        normalize_glob_list(["src/../secret.txt"])
    assert traversal.value.reason_code == "INVALID_OWNED_GLOB"


def test_glob_collision_poach_rejected_exact_globstar_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    engine = WorkMarketEngine(tmp_path / "events.jsonl")
    engine.post_task(
        "t-exact", "Exact", ["fractalpus/board_cells/a.py"], now="2026-12-27T10:00:00Z"
    )
    engine.post_task(
        "t-dup",
        "Exact dup",
        ["fractalpus/board_cells/a.py"],
        now="2026-12-27T10:00:00Z",
    )
    engine.post_task(
        "t-star", "Globstar", ["fractalpus/**/*.py"], now="2026-12-27T10:00:00Z"
    )
    engine.post_task(
        "t-prefix", "Prefix dir", ["fractalpus/board_cells"], now="2026-12-27T10:00:00Z"
    )

    engine.claim_task("t-exact", "w1", ttl_seconds=300, now="2026-12-27T10:00:01Z")

    for colliding_id in ("t-dup", "t-star", "t-prefix"):
        with pytest.raises(WorkMarketError) as exc_info:
            engine.claim_task(
                colliding_id, "w2", ttl_seconds=300, now="2026-12-27T10:00:02Z"
            )
        assert exc_info.value.reason_code == "GLOB_COLLISION"
        assert "POACH_REJECTED" in str(exc_info.value)


def test_disjoint_tasks_hold_concurrent_leases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    engine = WorkMarketEngine(tmp_path / "events.jsonl")
    engine.post_task(
        "t1", "Mod A", ["fractalpus/mod_a/*.py"], now="2026-12-27T10:00:00Z"
    )
    engine.post_task(
        "t2", "Mod B", ["fractalpus/mod_b/*.py"], now="2026-12-27T10:00:00Z"
    )

    l1 = engine.claim_task("t1", "w1", ttl_seconds=300, now="2026-12-27T10:00:01Z")
    l2 = engine.claim_task("t2", "w2", ttl_seconds=300, now="2026-12-27T10:00:02Z")
    assert l1["fencing_token"] == 1
    assert l2["fencing_token"] == 2

    state = replay_log(tmp_path / "events.jsonl")
    assert "t1" in state["active_leases"]
    assert "t2" in state["active_leases"]
    assert len(state["active_leases"]) == 2


def test_ttl_expiry_reap_requeues_and_advances_fencing_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    engine = WorkMarketEngine(tmp_path / "events.jsonl")
    engine.post_task("t1", "Work", ["src/core.py"], now="2026-12-27T10:00:00Z")
    engine.post_task("t2", "Sibling", ["src/core.py"], now="2026-12-27T10:00:00Z")

    l1 = engine.claim_task("t1", "w1", ttl_seconds=60, now="2026-12-27T10:00:00Z")
    assert l1["fencing_token"] == 1

    # Not yet expired at +30s
    assert engine.reap_expired_leases(now="2026-12-27T10:00:30Z") == []

    # Expired at +60s
    reaped = engine.reap_expired_leases(now="2026-12-27T10:01:00Z")
    assert len(reaped) == 1
    assert reaped[0]["event_type"] == EVENT_LEASE_EXPIRED_REQUEUED

    state_after_reap = replay_log(tmp_path / "events.jsonl")
    assert state_after_reap["tasks"]["t1"]["status"] == "OPEN"
    assert state_after_reap["active_leases"] == {}
    assert state_after_reap["fencing_counter"] == 1

    l2 = engine.claim_task("t2", "w2", ttl_seconds=60, now="2026-12-27T10:01:05Z")
    assert l2["fencing_token"] == 2


def test_heartbeat_renews_and_rejects_stale_token_and_expired_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    engine = WorkMarketEngine(tmp_path / "events.jsonl")
    engine.post_task("t1", "Work", ["src/hb.py"], now="2026-12-27T10:00:00Z")
    claim = engine.claim_task("t1", "w1", ttl_seconds=60, now="2026-12-27T10:00:00Z")
    tok = claim["fencing_token"]

    hb = engine.heartbeat_lease(
        "t1",
        fencing_token=tok,
        worker_id="w1",
        ttl_seconds=120,
        now="2026-12-27T10:00:30Z",
    )
    assert hb["event_type"] == EVENT_LEASE_HEARTBEAT
    assert hb["payload"]["expires_at"] == "2026-12-27T10:02:30Z"

    with pytest.raises(WorkMarketError) as stale:
        engine.heartbeat_lease("t1", fencing_token=tok + 99, now="2026-12-27T10:00:40Z")
    assert stale.value.reason_code == "STALE_FENCING_TOKEN"

    with pytest.raises(WorkMarketError) as expired:
        engine.heartbeat_lease("t1", fencing_token=tok, now="2026-12-27T10:03:00Z")
    assert expired.value.reason_code == "LEASE_EXPIRED"


def test_verify_head_sha_gate_rejects_invalid_shas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    engine = WorkMarketEngine(tmp_path / "events.jsonl")
    engine.post_task("t1", "Work", ["src/sha.py"], now="2026-12-27T10:00:00Z")
    tok = engine.claim_task("t1", "w1", ttl_seconds=300, now="2026-12-27T10:00:00Z")[
        "fencing_token"
    ]

    for bad_sha in ("", "   ", "abc", "not-hex-sha", "g" * 12, "a" * 65):
        with pytest.raises(WorkMarketError) as exc_info:
            engine.verify_head_sha_gate(
                "t1", bad_sha, "deadbeef1234", fencing_token=tok
            )
        assert exc_info.value.reason_code == "INVALID_HEAD_SHA"


def test_verify_head_sha_gate_rejects_mismatch_and_blocks_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    engine = WorkMarketEngine(tmp_path / "events.jsonl")
    engine.post_task("t1", "Work", ["src/gate.py"], now="2026-12-27T10:00:00Z")
    tok = engine.claim_task("t1", "w1", ttl_seconds=300, now="2026-12-27T10:00:00Z")[
        "fencing_token"
    ]

    with pytest.raises(WorkMarketError) as exc_info:
        engine.verify_head_sha_gate(
            "t1",
            "aaaaaaa1111111",
            "bbbbbbb2222222",
            fencing_token=tok,
            now="2026-12-27T10:00:10Z",
        )
    assert exc_info.value.reason_code == "STALE_HEAD_SHA"

    state = replay_log(tmp_path / "events.jsonl")
    assert "t1" not in state["verified_head_shas"]

    with pytest.raises(WorkMarketError) as merge_err:
        engine.merge_task(
            "t1", "bbbbbbb2222222", fencing_token=tok, now="2026-12-27T10:00:11Z"
        )
    assert merge_err.value.reason_code == "HEAD_SHA_NOT_VERIFIED"


def test_verify_head_sha_gate_enforces_fencing_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    engine = WorkMarketEngine(tmp_path / "events.jsonl")
    engine.post_task("t1", "Work", ["src/fence.py"], now="2026-12-27T10:00:00Z")
    tok1 = engine.claim_task("t1", "w1", ttl_seconds=60, now="2026-12-27T10:00:00Z")[
        "fencing_token"
    ]
    engine.reap_expired_leases(now="2026-12-27T10:01:05Z")
    tok2 = engine.claim_task("t1", "w2", ttl_seconds=60, now="2026-12-27T10:01:10Z")[
        "fencing_token"
    ]
    assert tok2 > tok1

    with pytest.raises(WorkMarketError) as stale:
        engine.verify_head_sha_gate(
            "t1",
            "1234567890abcdef",
            "1234567890abcdef",
            fencing_token=tok1,
            now="2026-12-27T10:01:15Z",
        )
    assert stale.value.reason_code == "STALE_FENCING_TOKEN"


def test_merge_task_gates_and_releases_owned_globs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    engine = WorkMarketEngine(tmp_path / "events.jsonl")
    engine.post_task("t1", "First", ["src/shared.py"], now="2026-12-27T10:00:00Z")
    engine.post_task("t2", "Followup", ["src/shared.py"], now="2026-12-27T10:00:00Z")

    tok1 = engine.claim_task("t1", "w1", ttl_seconds=300, now="2026-12-27T10:00:01Z")[
        "fencing_token"
    ]
    sha = "abcdef1234567890"
    engine.verify_head_sha_gate(
        "t1", sha, sha, fencing_token=tok1, now="2026-12-27T10:00:05Z"
    )

    # Trying to merge with a different SHA after verification must fail closed
    with pytest.raises(WorkMarketError) as drift:
        engine.merge_task(
            "t1", "0987654321fedcba", fencing_token=tok1, now="2026-12-27T10:00:06Z"
        )
    assert drift.value.reason_code == "STALE_HEAD_SHA"

    merged = engine.merge_task(
        "t1", sha, fencing_token=tok1, now="2026-12-27T10:00:07Z"
    )
    assert merged["event_type"] == EVENT_MERGED

    # Now t2 on the exact same glob can claim cleanly
    l2 = engine.claim_task("t2", "w2", ttl_seconds=300, now="2026-12-27T10:00:10Z")
    assert l2["fencing_token"] == 2
    state = replay_log(tmp_path / "events.jsonl")
    assert state["tasks"]["t1"]["status"] == "MERGED"
    assert state["tasks"]["t2"]["status"] == "LEASED"


def test_deterministic_replay_parity_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    log_path = tmp_path / "events.jsonl"
    engine_a = WorkMarketEngine(log_path)
    engine_a.post_task("t1", "One", ["a/b.py"], now="2026-12-27T10:00:00Z")
    tok = engine_a.claim_task(
        "t1", "w1", ttl_seconds=300, bid_score=4.2, now="2026-12-27T10:00:05Z"
    )["fencing_token"]
    engine_a.heartbeat_lease("t1", fencing_token=tok, now="2026-12-27T10:00:15Z")
    sha = "1234567abcdef0"
    engine_a.verify_head_sha_gate(
        "t1", sha, sha, fencing_token=tok, now="2026-12-27T10:00:20Z"
    )
    engine_a.merge_task("t1", sha, fencing_token=tok, now="2026-12-27T10:00:25Z")

    snap_1 = engine_a.canonical_state_json()
    engine_b = WorkMarketEngine(log_path)
    snap_2 = engine_b.canonical_state_json()
    events = read_events(log_path)
    snap_3 = json.dumps(
        replay_events(events), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )

    assert snap_1 == snap_2 == snap_3


def test_replay_rejects_tampered_log_fail_closed(tmp_path: Path) -> None:
    log_path = tmp_path / "events.jsonl"
    engine = WorkMarketEngine(log_path)
    engine.post_task("t1", "Original", ["src/a.py"], now="2026-12-27T10:00:00Z")

    raw = json.loads(log_path.read_text(encoding="utf-8").strip())
    raw["payload"]["title"] = "Tampered"
    log_path.write_text(json.dumps(raw) + "\n", encoding="utf-8")

    with pytest.raises(WorkMarketError) as exc_info:
        replay_log(log_path, verify_chain_integrity=True)
    assert exc_info.value.reason_code == "CHAIN_INTEGRITY_ERROR"


def test_native_portal_fallback_when_binary_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    monkeypatch.setenv("PATH", "")

    res = dispatch_native_board_ship("status", [])
    assert res["ok"] is False
    assert res["backend"] == "python_parity_fallback"
    assert res["reason"] == "NATIVE_BINARY_ABSENT"

    overlap = check_glob_overlap_portal(
        "fractalpus/**/*.py", "fractalpus/board_cells/x.py"
    )
    assert overlap["ok"] is True
    assert overlap["backend"] == "python_parity_fallback"
    assert overlap["overlaps"] is True


def test_native_portal_fallback_on_nonzero_invalid_json_and_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Non-zero exit
    shim_fail = _make_native_shim(tmp_path, "shim_fail", "import sys\nsys.exit(2)\n")
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(shim_fail))
    res_fail = dispatch_native_board_ship("glob-overlap", ["a", "b"])
    assert res_fail["ok"] is False
    assert res_fail["reason"] == "NATIVE_NONZERO_EXIT"
    assert res_fail["backend"] == "python_parity_fallback"

    # 2. Invalid JSON
    shim_bad_json = _make_native_shim(tmp_path, "shim_bad_json", "print('not-json')\n")
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(shim_bad_json))
    res_json = dispatch_native_board_ship("glob-overlap", ["a", "b"])
    assert res_json["ok"] is False
    assert res_json["reason"] == "NATIVE_INVALID_JSON"

    # 3. Unsupported subcommand
    shim_unsup = _make_native_shim(
        tmp_path,
        "shim_unsup",
        "import sys\nsys.stderr.write('error: unknown subcommand\\n')\nsys.exit(1)\n",
    )
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(shim_unsup))
    res_unsup = run_board_ship_portal(
        "glob-overlap",
        ["a.py", "b.py"],
        fallback_fn=lambda: {"overlaps": False},
    )
    assert res_unsup["ok"] is True
    assert res_unsup["backend"] == "python_parity_fallback"
    assert res_unsup["fallback_reason"] == "NATIVE_UNSUPPORTED_SUBCOMMAND"
    assert res_unsup["payload"] == {"overlaps": False}


def test_native_portal_success_path_with_real_shim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shim_ok = _make_native_shim(
        tmp_path,
        "shim_ok",
        (
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "if len(args) >= 4 and args[0] == 'board-ship' and args[1] == 'glob-overlap' and args[2] == '--':\n"
            "    print(json.dumps({'overlaps': False, 'source': 'rust_shim'}))\n"
            "elif len(args) >= 2 and args[0] == 'board-ship' and args[1] == 'status':\n"
            "    print(json.dumps({'ok': True, 'source': 'rust_shim'}))\n"
            "else:\n"
            "    sys.exit(1)\n"
        ),
    )
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(shim_ok))

    res = check_glob_overlap_portal("fractalpus/a.py", "fractalpus/a.py")
    assert res["ok"] is True
    assert res["backend"] == "native"
    assert res["overlaps"] is False

    engine = WorkMarketEngine(tmp_path / "events.jsonl")
    assert engine.portal_backend == "native"


def test_cli_end_to_end_and_telemetry_receipts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    monkeypatch.setenv("PATH", "")

    rc, post_out = _run_cli(
        [
            "work-market",
            "post",
            "--task-id",
            "cli-1",
            "--title",
            "CLI Test Task",
            "--owned-globs",
            "fractalpus/cli_a.py,fractalpus/cli_b.py",
            "--now",
            "2026-12-27T12:00:00Z",
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert post_out["ok"] is True
    assert post_out["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert post_out["decision_effect"]["schema_version"] == "DecisionEffectV1"

    rc, claim_out = _run_cli(
        [
            "work-market",
            "claim",
            "--task-id",
            "cli-1",
            "--worker-id",
            "worker-cli",
            "--ttl-seconds",
            "300",
            "--bid-score",
            "8.0",
            "--now",
            "2026-12-27T12:00:05Z",
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    tok = claim_out["fencing_token"]
    assert tok == 1

    # Mismatched SHA -> exit 1, STALE_HEAD_SHA
    rc, bad_sha_out = _run_cli(
        [
            "work-market",
            "verify-sha",
            "--task-id",
            "cli-1",
            "--approved-sha",
            "1111111abcdef",
            "--current-sha",
            "2222222abcdef",
            "--fencing-token",
            str(tok),
            "--merge",
            "--now",
            "2026-12-27T12:00:10Z",
            "--json",
        ],
        capsys,
    )
    assert rc == 1
    assert bad_sha_out["ok"] is False
    assert bad_sha_out["reason_code"] == "STALE_HEAD_SHA"
    assert bad_sha_out["decision_effect"]["claimed_state"] == "INVOKED"

    # Matching SHA + --merge -> exit 0
    rc, merge_out = _run_cli(
        [
            "work-market",
            "verify-sha",
            "--task-id",
            "cli-1",
            "--approved-sha",
            "3333333abcdef",
            "--current-sha",
            "3333333abcdef",
            "--fencing-token",
            str(tok),
            "--merge",
            "--now",
            "2026-12-27T12:00:15Z",
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert merge_out["merged"] is True

    # Replay with chain verification
    rc, replay_out = _run_cli(
        ["work-market", "replay", "--verify-chain", "--json"], capsys
    )
    assert rc == 0
    assert replay_out["chain"]["ok"] is True
    assert replay_out["state"]["tasks"]["cli-1"]["status"] == "MERGED"

    # Status
    rc, status_out = _run_cli(["work-market", "status", "--json"], capsys)
    assert rc == 0
    assert status_out["backend"] == "python_parity_fallback"
    assert status_out["chain_verified"] is True

    # Capability/organ ledger emitted under FRACTALPUS_OPS_DIR
    ops_files = list(ops_dir.glob("*.jsonl"))
    assert any(p.name == "work_market_events.jsonl" for p in ops_files)
    assert any(
        p.stat().st_size > 0 and p.name != "work_market_events.jsonl" for p in ops_files
    )


def test_command_spec_discovery() -> None:
    spec = get_command_spec("work-market")
    assert spec is not None
    assert spec.name == "work-market"
    assert spec.group == "board"
    assert callable(spec.register_parser)
    assert callable(spec.handler)


def test_concurrent_claims_preserve_chain_and_disjointness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    monkeypatch.setenv("PATH", "")
    log_path = tmp_path / "concurrent.jsonl"
    engine = WorkMarketEngine(log_path)
    engine.post_task("d1", "Disjoint 1", ["src/d1/*.py"], now="2026-12-27T10:00:00Z")
    engine.post_task("d2", "Disjoint 2", ["src/d2/*.py"], now="2026-12-27T10:00:00Z")
    engine.post_task(
        "o1", "Overlap 1", ["src/shared/mod.py"], now="2026-12-27T10:00:00Z"
    )
    engine.post_task("o2", "Overlap 2", ["src/shared/*.py"], now="2026-12-27T10:00:00Z")

    def _try_claim(tid: str, wid: str) -> str:
        try:
            WorkMarketEngine(log_path).claim_task(
                tid, wid, ttl_seconds=300, now="2026-12-27T10:00:05Z"
            )
            return "OK"
        except WorkMarketError as exc:
            return exc.reason_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        disjoint_results = list(
            pool.map(lambda p: _try_claim(*p), [("d1", "w1"), ("d2", "w2")])
        )
    assert disjoint_results == ["OK", "OK"]
    assert verify_log_chain(log_path)["ok"] is True

    with ThreadPoolExecutor(max_workers=2) as pool:
        overlap_results = list(
            pool.map(lambda p: _try_claim(*p), [("o1", "w3"), ("o2", "w4")])
        )
    assert overlap_results.count("OK") == 1
    assert overlap_results.count("GLOB_COLLISION") == 1
    assert verify_log_chain(log_path)["ok"] is True


def test_claim_task_reap_expired_true_and_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    monkeypatch.setenv("PATH", "")
    log_path = tmp_path / "reap.jsonl"
    engine = WorkMarketEngine(log_path)
    engine.post_task("t1", "First", ["src/shared.py"], now="2026-12-27T10:00:00Z")
    engine.post_task("t2", "Second", ["src/shared.py"], now="2026-12-27T10:00:00Z")

    engine.claim_task("t1", "w1", ttl_seconds=60, now="2026-12-27T10:00:00Z")

    # reap_expired=False must reject expired-unreaped overlapping claim fail-closed
    with pytest.raises(WorkMarketError) as exc_info:
        engine.claim_task(
            "t2", "w2", ttl_seconds=60, now="2026-12-27T10:02:00Z", reap_expired=False
        )
    assert exc_info.value.reason_code == "GLOB_COLLISION"
    assert exc_info.value.detail.get("expired_unreaped") is True

    # Default reap_expired=True emits LEASE_EXPIRED_REQUEUED and grants t2 cleanly
    granted = engine.claim_task("t2", "w2", ttl_seconds=60, now="2026-12-27T10:02:00Z")
    assert granted["fencing_token"] == 2
    state = replay_log(log_path)
    assert "t1" not in state["active_leases"]
    assert "t2" in state["active_leases"]
    assert len(state["expired_leases"]) == 1


def test_non_finite_floats_and_invalid_timestamp_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    engine = WorkMarketEngine(tmp_path / "num.jsonl")
    engine.post_task("t1", "Numeric", ["src/num.py"], now="2026-12-27T10:00:00Z")

    with pytest.raises(WorkMarketError) as bad_ts:
        engine.post_task("t2", "Bad TS", ["src/ts.py"], now="not-a-timestamp")
    assert bad_ts.value.reason_code == "INVALID_TIMESTAMP"

    for bad_priority in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(WorkMarketError) as pri_err:
            engine.post_task("t3", "Bad Pri", ["src/pri.py"], priority=bad_priority)
        assert pri_err.value.reason_code == "INVALID_NUMERIC"

    for bad_ttl in (float("nan"), float("inf"), 0, -5):
        with pytest.raises(WorkMarketError) as ttl_err:
            engine.claim_task(
                "t1", "w1", ttl_seconds=bad_ttl, now="2026-12-27T10:00:01Z"
            )
        assert ttl_err.value.reason_code == "INVALID_TTL"

    for bad_bid in (float("nan"), float("inf")):
        with pytest.raises(WorkMarketError) as bid_err:
            engine.submit_bid("t1", "w1", bad_bid, now="2026-12-27T10:00:02Z")
        assert bid_err.value.reason_code == "INVALID_BID_SCORE"


def test_submit_bid_on_merged_task_rejected_and_replay_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    monkeypatch.setenv("PATH", "")
    log_path = tmp_path / "merged.jsonl"
    engine = WorkMarketEngine(log_path)
    engine.post_task("m1", "Merge Me", ["src/m.py"], now="2026-12-27T10:00:00Z")
    tok = engine.claim_task("m1", "w1", ttl_seconds=300, now="2026-12-27T10:00:01Z")[
        "fencing_token"
    ]
    sha = "abcdef1234567890"
    engine.verify_head_sha_gate(
        "m1", sha, sha, fencing_token=tok, now="2026-12-27T10:00:02Z"
    )
    engine.merge_task("m1", sha, fencing_token=tok, now="2026-12-27T10:00:03Z")

    with pytest.raises(WorkMarketError) as bid_err:
        engine.submit_bid("m1", "w2", 5.0, now="2026-12-27T10:00:04Z")
    assert bid_err.value.reason_code == "TASK_ALREADY_MERGED"

    with pytest.raises(WorkMarketError) as inv_ev:
        replay_events([{"seq": 1}])
    assert inv_ev.value.reason_code == "INVALID_EVENT"

    # Tamper log and verify CLI `work-market replay` without --verify-chain reports ok=False
    bad_log = tmp_path / "tampered.jsonl"
    bad_log.write_text(
        log_path.read_text(encoding="utf-8").replace("Merge Me", "Tampered"),
        encoding="utf-8",
    )
    rc, replay_out = _run_cli(
        ["work-market", "replay", "--log", str(bad_log), "--json"], capsys
    )
    assert rc == 0
    assert replay_out["ok"] is False
    assert replay_out["chain"]["ok"] is False

    # Top-level `work-market --json` (no subcommand) works cleanly
    rc, status_out = _run_cli(["work-market", "--json", "--log", str(log_path)], capsys)
    assert rc == 0
    assert status_out["ok"] is True
    assert status_out["command"] == "status"


def test_work_market_modular_cells_size_lf_and_commands_live_invocation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    facade = repo_root / "fractalpus" / "board_cells" / "native_work_market_portal.py"
    subpkg_dir = repo_root / "fractalpus" / "board_cells" / "work_market"
    assert subpkg_dir.is_dir()

    facade_raw = facade.read_bytes()
    assert b"\r\n" not in facade_raw, (
        "native_work_market_portal.py must use LF line endings only"
    )
    facade_lines = len(facade_raw.decode("utf-8").splitlines())
    assert facade_lines < 150, (
        f"native_work_market_portal.py has {facade_lines} lines (expected < 150)"
    )

    subpkg_files = sorted(subpkg_dir.glob("*.py"))
    assert len(subpkg_files) >= 3
    for py_file in subpkg_files:
        raw = py_file.read_bytes()
        assert b"\r\n" not in raw, f"{py_file.name} must use LF line endings only"
        line_count = len(raw.decode("utf-8").splitlines())
        assert line_count < 550, (
            f"{py_file.name} has {line_count} lines (ceiling < 550)"
        )

    # Live invocation via fractalpus.commands registry entrypoint
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    monkeypatch.setenv("PATH", "")
    spec = get_command_spec("work-market")
    assert spec is not None
    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command")
    spec.register_parser(sub)
    log_path = tmp_path / "live_cmd.jsonl"
    args = parser.parse_args(
        ["work-market", "status", "--log", str(log_path), "--json"]
    )
    assert int(spec.handler(args)) == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["ok"] is True
    assert payload["chain_verified"] is True
    assert payload["backend"] == "python_parity_fallback"
