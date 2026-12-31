"""Behavioral contract tests for SmartScript v2 native bridges (#7019).

Covers fallback parity telemetry, deterministic WAL dedup keys, and fail-closed
verification receipts across:
- ``fractalpus.smartscripts.native_executor_bridge``
- ``fractalpus.smartscripts.native_verify_bridge``
- ``fractalpus.smartscripts.native_wal_dedup_bridge``
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from fractalpus.smartscripts.native_executor_bridge import (
    FALLBACK_BACKEND,
    SCHEMA_VERSION,
    _invoke_native_runtime,
    execute_smartscript_v2_dag,
    verify_dag_differential_parity,
)
from fractalpus.smartscripts.native_verify_bridge import (
    canonicalize_smartscript_v2_pack,
    verify_smartscript_v2_file,
    verify_smartscript_v2_pack,
)
from fractalpus.smartscripts.native_wal_dedup_bridge import (
    compute_wal_digest,
    dedup_and_verify_wal_events,
    dedup_and_verify_wal_file,
)


def _sample_workflow() -> dict[str, object]:
    return {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": "wf-contract-demo",
        "input_schema": [
            {"name": "greeting", "type": "str", "required": True},
        ],
        "steps": [
            {
                "id": "s1",
                "kind": "pure_transform",
                "op": "upper",
                "template": "${greeting}",
            },
            {
                "id": "s2",
                "kind": "pure_transform",
                "op": "strip",
                "depends_on": ["s1"],
                "template": "  ${steps.s1.output}!  ",
            },
        ],
    }


def _signed_pack(pack_id: str = "pack-contract-1") -> dict[str, object]:
    body: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "id": pack_id,
        "steps": [{"id": "s1", "kind": "pure_transform", "op": "identity"}],
    }
    digest = hashlib.sha256(canonicalize_smartscript_v2_pack(body).encode("utf-8")).hexdigest()
    body["seal_sha256"] = digest
    return body


# ---------------------------------------------------------------------------
# 1. native_executor_bridge contracts
# ---------------------------------------------------------------------------


def test_executor_fallback_telemetry_when_disabled() -> None:
    res = execute_smartscript_v2_dag(
        _sample_workflow(),
        {"greeting": "hello"},
        dry_run=True,
        prefer_native=False,
    )
    assert res["ok"] is True
    assert res["used_native"] is False
    assert res["backend"] == FALLBACK_BACKEND
    assert res["fallback_reason"] == "prefer_native_disabled"
    assert res["native_elapsed_ms"] is None
    assert res["execution_order"] == ["s1", "s2"]
    assert res["steps"][1]["output"] == "HELLO!"


def test_executor_fallback_telemetry_when_binary_missing(tmp_path: Path) -> None:
    missing_bin = tmp_path / "does_not_exist_runtime.exe"
    res = execute_smartscript_v2_dag(
        _sample_workflow(),
        {"greeting": "hi"},
        dry_run=True,
        prefer_native=True,
        native_bin=missing_bin,
    )
    assert res["ok"] is True
    assert res["used_native"] is False
    assert res["backend"] == FALLBACK_BACKEND
    assert res["fallback_reason"] == "native_binary_unavailable"
    assert res["binary_sha256"] is None


def test_executor_differential_parity_report() -> None:
    report = verify_dag_differential_parity(
        _sample_workflow(),
        {"greeting": "world"},
        dry_run=True,
        native_bin=Path("nonexistent_runtime_bin"),
    )
    assert report["schema_version"] == SCHEMA_VERSION
    assert report["parity_ok"] is True
    assert report["mismatches"] == []
    assert report["native"]["steps"] == report["python"]["steps"]


def test_executor_invoke_native_fails_closed_on_nonzero_exit_claiming_ok(tmp_path: Path) -> None:
    fake_bin = tmp_path / "fake_runtime"
    fake_bin.write_bytes(b"")
    payload = {
        "schema_version": SCHEMA_VERSION,
        "ok": True,
        "backend": "native_blood_s0",
        "workflow_id": "wf",
        "dry_run": True,
        "error": "",
        "error_code": "",
        "execution_order": [],
        "coerced_inputs": {},
        "steps": [],
        "elapsed_us": 10,
        "native_elapsed_ms": 0.01,
    }
    fake_proc = subprocess.CompletedProcess(
        args=[str(fake_bin)],
        returncode=1,
        stdout=json.dumps(payload),
        stderr="",
    )
    with patch(
        "fractalpus.smartscripts.native_executor_bridge.subprocess.run",
        return_value=fake_proc,
    ):
        parsed, err, _wall_ms = _invoke_native_runtime(fake_bin, {}, timeout_s=2.0)

    assert parsed is None
    assert err == "schema_mismatch:nonzero_exit_claims_ok"


def test_executor_dag_error_codes_fail_closed() -> None:
    cycle_wf = {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": "cycle-wf",
        "steps": [
            {"id": "a", "depends_on": ["b"]},
            {"id": "b", "depends_on": ["a"]},
        ],
    }
    res_cycle = execute_smartscript_v2_dag(cycle_wf, prefer_native=False)
    assert res_cycle["ok"] is False
    assert res_cycle["error_code"] == "CYCLE_DETECTED"

    missing_dep_wf = {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": "missing-dep",
        "steps": [{"id": "a", "depends_on": ["ghost"]}],
    }
    res_missing = execute_smartscript_v2_dag(missing_dep_wf, prefer_native=False)
    assert res_missing["ok"] is False
    assert res_missing["error_code"] == "MISSING_DEPENDENCY"

    dup_wf = {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": "dup-id",
        "steps": [{"id": "a"}, {"id": "a"}],
    }
    res_dup = execute_smartscript_v2_dag(dup_wf, prefer_native=False)
    assert res_dup["ok"] is False
    assert res_dup["error_code"] == "DUPLICATE_STEP_ID"


# ---------------------------------------------------------------------------
# 2. native_verify_bridge contracts
# ---------------------------------------------------------------------------


def test_verify_canonicalize_is_order_independent_and_strips_seals() -> None:
    p1 = {"b": 2, "a": 1, "seal_sha256": "abc", "sha256": "def"}
    p2 = {"a": 1, "b": 2}
    assert canonicalize_smartscript_v2_pack(p1) == canonicalize_smartscript_v2_pack(p2)


def test_verify_pack_valid_and_fail_closed_reasons() -> None:
    pack = _signed_pack()
    ok_res = verify_smartscript_v2_pack(pack, prefer_native=False)
    assert ok_res["ok"] is True
    assert ok_res["verified"] is True
    assert ok_res["reason"] == "verified"
    assert ok_res["used_native"] is False
    assert ok_res["fallback_reason"] == "prefer_native_false"

    non_map = verify_smartscript_v2_pack("not-a-dict", prefer_native=False)  # type: ignore[arg-type]
    assert non_map["ok"] is False
    assert non_map["verified"] is False
    assert non_map["reason"] == "INVALID_JSON"

    bad_schema = {"schema_version": "smartscript.v1", "id": "x", "steps": []}
    schema_res = verify_smartscript_v2_pack(bad_schema, prefer_native=False)
    assert schema_res["ok"] is False
    assert schema_res["reason"] == "SCHEMA_INVALID"

    no_digest = dict(pack)
    no_digest.pop("seal_sha256")
    miss_res = verify_smartscript_v2_pack(no_digest, prefer_native=False)
    assert miss_res["ok"] is False
    assert miss_res["reason"] == "MISSING_DIGEST"

    mal_digest = verify_smartscript_v2_pack(no_digest, expected_sha256="NOT_HEX", prefer_native=False)
    assert mal_digest["ok"] is False
    assert mal_digest["reason"] == "MALFORMED_DIGEST"

    mismatch = verify_smartscript_v2_pack(no_digest, expected_sha256="0" * 64, prefer_native=False)
    assert mismatch["ok"] is False
    assert mismatch["reason"] == "SHA256_MISMATCH"


def test_verify_pack_fails_closed_when_native_has_schema_errors(tmp_path: Path) -> None:
    fake_bin = tmp_path / "fake_verify"
    fake_bin.write_bytes(b"")
    pack = _signed_pack()
    native_reply = {
        "ok": True,
        "verified": True,
        "reason": "verified",
        "pack_id": "pack-contract-1",
        "expected_sha256": pack["seal_sha256"],
        "actual_sha256": pack["seal_sha256"],
        "schema_errors": ["unexpected schema error"],
    }
    with patch(
        "fractalpus.smartscripts.native_verify_bridge._invoke_native_verify",
        return_value=(native_reply, "ok"),
    ):
        res = verify_smartscript_v2_pack(pack, prefer_native=True, native_bin=fake_bin)
    assert res["ok"] is False
    assert res["verified"] is False
    assert res["schema_errors"] == ["unexpected schema error"]


def test_verify_file_handles_bom_and_missing(tmp_path: Path) -> None:
    pack = _signed_pack("pack-bom")
    bom_file = tmp_path / "pack_bom.json"
    bom_file.write_text(json.dumps(pack), encoding="utf-8-sig")
    res = verify_smartscript_v2_file(bom_file, prefer_native=False)
    assert res["ok"] is True
    assert res["verified"] is True

    missing_res = verify_smartscript_v2_file(tmp_path / "missing.json", prefer_native=False)
    assert missing_res["ok"] is False
    assert missing_res["reason"] == "INVALID_JSON"
    assert missing_res["fallback_reason"] == "file_read_error"


# ---------------------------------------------------------------------------
# 3. native_wal_dedup_bridge contracts
# ---------------------------------------------------------------------------


def test_wal_digest_is_deterministic_16_hex() -> None:
    d1 = compute_wal_digest("evt-1", "payload-a")
    d2 = compute_wal_digest("evt-1", "payload-a")
    d3 = compute_wal_digest("evt-1", "payload-b")
    d4 = compute_wal_digest("evt-2", "payload-a")
    assert d1 == d2
    assert len(d1) == 16
    assert d1 == d1.lower()
    assert d1 != d3
    assert d1 != d4


def test_wal_dedup_removes_exact_duplicates_and_canonicalizes_dicts() -> None:
    payload_a = {"b": 2, "a": 1}
    payload_b = {"a": 1, "b": 2}
    canonical = json.dumps(payload_a, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    digest = compute_wal_digest("e1", canonical)
    res = dedup_and_verify_wal_events(
        [
            {"event_id": "e1", "payload": payload_a, "digest": digest},
            {"event_id": "e1", "payload": payload_b, "digest": digest},
            {"event_id": "e2", "payload": "ok", "digest": compute_wal_digest("e2", "ok")},
        ],
        prefer_native=False,
    )
    assert res["ok"] is True
    assert res["valid"] is True
    assert res["total_input"] == 3
    assert res["unique_count"] == 2
    assert res["duplicates_removed"] == 1
    assert [ev["event_id"] for ev in res["events"]] == ["e1", "e2"]


def test_wal_dedup_fails_closed_on_conflicts_mismatches_and_malformed() -> None:
    d_good = compute_wal_digest("e1", "one")
    d_other = compute_wal_digest("e1", "two")
    conflict_res = dedup_and_verify_wal_events(
        [
            {"event_id": "e1", "payload": "one", "digest": d_good},
            {"event_id": "e1", "payload": "two", "digest": d_other},
        ],
        prefer_native=False,
    )
    assert conflict_res["valid"] is False
    assert conflict_res["conflict_count"] == 1

    mismatch_res = dedup_and_verify_wal_events(
        [{"event_id": "e1", "payload": "one", "digest": "0" * 16}],
        prefer_native=False,
    )
    assert mismatch_res["valid"] is False
    assert mismatch_res["mismatch_count"] == 1

    non_seq = dedup_and_verify_wal_events("bad-input", prefer_native=False)
    assert non_seq["ok"] is False
    assert non_seq["valid"] is False
    assert non_seq["malformed_count"] == 1


def test_wal_dedup_native_fails_closed_on_nonzero_counters(tmp_path: Path) -> None:
    fake_bin = tmp_path / "fake_wal"
    fake_bin.write_bytes(b"")
    native_reply = {
        "ok": True,
        "valid": True,
        "events": [],
        "duplicates_removed": 0,
        "mismatch_count": 1,
        "conflict_count": 0,
        "malformed_count": 0,
    }
    with patch(
        "fractalpus.smartscripts.native_wal_dedup_bridge._invoke_native_wal_dedup",
        return_value=(native_reply, "ok"),
    ):
        res = dedup_and_verify_wal_events(
            [{"event_id": "e1", "payload": "p", "digest": ""}],
            prefer_native=True,
            native_bin=fake_bin,
        )
    assert res["valid"] is False
    assert res["mismatch_count"] == 1


def test_wal_dedup_file_jsonl_and_missing(tmp_path: Path) -> None:
    jsonl = tmp_path / "events.jsonl"
    d1 = compute_wal_digest("e1", "alpha")
    jsonl.write_text(
        json.dumps({"event_id": "e1", "payload": "alpha", "digest": d1}) + "\n"
        + json.dumps({"event_id": "e1", "payload": "alpha", "digest": d1}) + "\n",
        encoding="utf-8",
    )
    res = dedup_and_verify_wal_file(jsonl, prefer_native=False)
    assert res["ok"] is True
    assert res["valid"] is True
    assert res["unique_count"] == 1
    assert res["duplicates_removed"] == 1

    missing = dedup_and_verify_wal_file(tmp_path / "missing.jsonl", prefer_native=False)
    assert missing["ok"] is False
    assert missing["valid"] is False
    assert missing["fallback_reason"] == "file_read_error"
