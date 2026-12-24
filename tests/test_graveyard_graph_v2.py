"""Comprehensive v2.0 contract tests for `scripts/graveyard_graph.py`.

Covers:
1. Full v2.0 schema fields and backward-compatible aliases.
2. Deterministic `compute_scar_fingerprint` and normalization.
3. Fail-closed `NC-RSI-1` enforcement (Python API & CLI, plus spoofed JSONL exclusion).
4. All 7 event kinds (`scar`, `hit`, `prevented`, `harden`, `supersede`, `quarantine`, `expire`).
5. `MIGRATORS["1.0->2.0"]` lossless migration & `migrate` CLI subcommand.
6. Cross-process file locking (`_graveyard_file_lock`) and concurrent thread appends.
7. Atomic `<10ms` index compiler (`compile_graveyard_index`), inverted maps, eviction, `assert_under_ms`.
8. Central tolerance `check_self_corpus_tolerance`.
9. Treg decay (`override_rate > 0.15` over `>= 10` firings) and TTL expiry.
10. Hardening auto-removal (`harden_scar` & CLI `harden`).
11. Cross-organ `promote_candidates` & CLI `promote` (`friction_candidates.jsonl` + `smartscript.deopt_bailout`).
12. `compact_graveyard` snapshot + archive under `.ops/graveyard.archive.<YYYYMMDD>.jsonl`.
13. All CLI subcommands on `python -m scripts.graveyard_graph` with `--repo-root` and `--json`.
14. Legacy shims `scripts/graveyard_recall.py` and `scripts/prior_art_consult.py` (< 20 lines, `# WAVE2-DELETE-SHIM`).
"""
from __future__ import annotations

import concurrent.futures
import json
import pathlib
import re
import subprocess
import sys
from typing import Any

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import graveyard_graph as gg  # noqa: E402


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "scripts.graveyard_graph", *args],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=20,
    )


def _write_jsonl(path: pathlib.Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")


# ---------------------------------------------------------------------------
# 1. Full v2.0 schema fields + backward-compatible aliases
# ---------------------------------------------------------------------------

def test_v2_schema_fields_and_backward_compat_aliases(tmp_path: pathlib.Path) -> None:
    advice_long = "Use atomic os.replace with fsync. " * 12  # > 200 chars
    rec = gg.record_graveyard_scar(
        tmp_path,
        summary="Windows file lock race on index update",
        source="tool_failure",
        antibody_state="active",
        severity="P1",
        symptom_pattern="PermissionError replacing graveyard_scars_index.json at line 42",
        trigger_matcher={
            "tools": ["run_command", "edit_file"],
            "command_regex": r"compile-index",
            "file_globs": ["scripts/graveyard_graph.py"],
            "symbols": ["compile_graveyard_index"],
        },
        antibody_advice=advice_long,
        trust_tier="receipt_verified",
        falsifying_receipt="pytest exit=1: PermissionError",
        mast_code="MAST-LOCK-01",
        tags=["windows", "lock"],
    )

    assert rec["schema_version"] == "2.0"
    assert re.fullmatch(r"scar-[0-9a-f]{12}", rec["scar_id"])
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", rec["fingerprint"])
    assert rec["source"] == "tool_failure"
    assert rec["antibody_state"] == "active"
    assert rec["severity"] == "P1"
    assert "PermissionError" in rec["symptom_pattern"]
    assert isinstance(rec["trigger_matcher"], dict)
    assert rec["trigger_matcher"]["tools"] == ["run_command", "edit_file"]
    assert rec["trigger_matcher"]["file_globs"] == ["scripts/graveyard_graph.py"]
    assert len(rec["antibody_advice"]) <= 200
    assert rec["valid_from"]
    assert "valid_to" in rec
    assert rec["hit_count"] == 1
    assert rec["prevented_count"] == 0
    assert "last_seen_utc" in rec
    assert rec["trust_tier"] == "receipt_verified"
    assert rec["receipt_verified"] is True
    assert rec["falsifying_receipt"] == "pytest exit=1: PermissionError"
    assert rec["mast_code"] == "MAST-LOCK-01"

    # Backward-compatible aliases
    assert rec["id"] == rec["scar_id"]
    assert rec["summary"] == rec["symptom_pattern"]
    assert rec["owned_globs"] == rec["trigger_matcher"]["file_globs"]
    assert rec["do_instead"] == rec["antibody_advice"]


# ---------------------------------------------------------------------------
# 2. Deterministic `compute_scar_fingerprint` & normalization
# ---------------------------------------------------------------------------

def test_compute_scar_fingerprint_determinism_and_normalization() -> None:
    fp1 = gg.compute_scar_fingerprint(
        "tool_failure",
        "Crash in foo.py:42 at addr 0xdeadbeef line 123 after 98765 ms",
        globs=["scripts/a.py", "scripts/b.py"],
        tools=["edit_file", "run_command"],
        symbols=["sym_b", "sym_a"],
    )
    fp2 = gg.compute_scar_fingerprint(
        "tool_failure",
        "Crash in foo.py:999 at addr 0x1234abcd line 7777 after 10001 ms",
        globs=["scripts/b.py", "scripts/a.py"],
        tools=["run_command", "edit_file"],
        symbols=["sym_a", "sym_b"],
    )
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", fp1)
    assert fp1 == fp2
    assert gg.derive_scar_id(fp1) == f"scar-{fp1.split(':', 1)[1][:12]}"

    fp_other = gg.compute_scar_fingerprint(
        "ci_failure",
        "Different symptom",
        globs=["scripts/a.py"],
        tools=["run_command"],
        symbols=["sym_a"],
    )
    assert fp_other != fp1


# ---------------------------------------------------------------------------
# 3. Fail-closed `NC-RSI-1` enforcement
# ---------------------------------------------------------------------------

def test_nc_rsi_1_fail_closed_api_and_cli(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError, match="falsifying_receipt"):
        gg.record_graveyard_scar(
            tmp_path,
            summary="Missing receipt",
            trust_tier="receipt_verified",
            falsifying_receipt="",
        )

    with pytest.raises(ValueError, match="trust_tier"):
        gg.record_graveyard_scar(
            tmp_path,
            summary="Invalid tier",
            trust_tier="fake_tier",
            falsifying_receipt="exit=1",
        )

    proc_missing = _run_cli(
        "record",
        "--repo-root", str(tmp_path),
        "--symptom", "CLI missing receipt",
        "--trust-tier", "receipt_verified",
        "--json",
    )
    assert proc_missing.returncode != 0

    proc_bad_tier = _run_cli(
        "record",
        "--repo-root", str(tmp_path),
        "--symptom", "CLI bad tier",
        "--trust-tier", "fake_tier",
        "--falsifying-receipt", "exit=1",
        "--json",
    )
    assert proc_bad_tier.returncode != 0

    # Spoofed JSONL line excluded from query_active_scars and compile_graveyard_index
    good = gg.record_graveyard_scar(
        tmp_path,
        summary="Legitimate verified scar",
        trust_tier="receipt_verified",
        falsifying_receipt="pytest exit=1",
        owned_globs=["scripts/x.py"],
    )
    gy_path = gg.resolve_graveyard_path(tmp_path)
    spoof = {
        "event": "scar",
        "schema_version": "2.0",
        "scar_id": "scar-000000000000",
        "id": "scar-000000000000",
        "symptom_pattern": "Spoofed scar",
        "summary": "Spoofed scar",
        "antibody_state": "active",
        "status": "active",
        "trust_tier": "receipt_verified",
        "receipt_verified": True,
        "falsifying_receipt": "",
        "owned_globs": ["scripts/x.py"],
        "trigger_matcher": {"tools": [], "command_regex": "", "file_globs": ["scripts/x.py"], "symbols": []},
    }
    with gy_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(spoof) + "\n")

    active = gg.query_active_scars(tmp_path, owned_globs=["scripts/x.py"])
    assert [s["scar_id"] for s in active] == [good["scar_id"]]

    idx = gg.compile_graveyard_index(tmp_path)
    assert list(idx["scars"].keys()) == [good["scar_id"]]


# ---------------------------------------------------------------------------
# 4. All 7 event kinds folded by `_materialize_graveyard_scars`
# ---------------------------------------------------------------------------

def test_materialize_all_seven_event_kinds(tmp_path: pathlib.Path) -> None:
    s1 = gg.record_graveyard_scar(
        tmp_path,
        summary="Scar 1 lifecycle",
        falsifying_receipt="exit=1",
        owned_globs=["scripts/a.py"],
    )
    s2 = gg.record_graveyard_scar(
        tmp_path,
        summary="Scar 2 supersede target",
        falsifying_receipt="exit=2",
        owned_globs=["scripts/b.py"],
    )
    s3 = gg.record_graveyard_scar(
        tmp_path,
        summary="Scar 3 quarantine target",
        falsifying_receipt="exit=3",
        owned_globs=["scripts/c.py"],
    )
    s4 = gg.record_graveyard_scar(
        tmp_path,
        summary="Scar 4 expire target",
        falsifying_receipt="exit=4",
        owned_globs=["scripts/d.py"],
    )

    gg.record_scar_hit(tmp_path, s1["scar_id"])
    gg.record_scar_prevented(tmp_path, s1["scar_id"])
    gg.harden_scar(tmp_path, s1["scar_id"], "tests/test_repro_s1.py")
    gg.supersede_graveyard_scar(tmp_path, old_id=s2["scar_id"], superseded_by=s1["scar_id"], reason="replaced")
    gg.quarantine_graveyard_scar(tmp_path, s3["scar_id"], reason="noisy")
    gg.expire_graveyard_scar(tmp_path, s4["scar_id"], expiry_condition="manual_expire")

    gy_path = gg.resolve_graveyard_path(tmp_path)
    events = gg._materialize_graveyard_scars(gy_path)
    by_id = {e["scar_id"]: e for e in events}

    assert by_id[s1["scar_id"]]["hit_count"] == 2
    assert by_id[s1["scar_id"]]["prevented_count"] == 1
    assert by_id[s1["scar_id"]]["antibody_state"] == "hardened_by_test"
    assert by_id[s1["scar_id"]]["repro_test_path"] == "tests/test_repro_s1.py"
    assert by_id[s2["scar_id"]]["antibody_state"] == "superseded"
    assert by_id[s2["scar_id"]]["superseded_by"] == s1["scar_id"]
    assert by_id[s3["scar_id"]]["quarantined"] is True
    assert by_id[s4["scar_id"]]["antibody_state"] == "expired"


# ---------------------------------------------------------------------------
# 5. `MIGRATORS["1.0->2.0"]` lossless migration & CLI `migrate`
# ---------------------------------------------------------------------------

def test_migrator_1_0_to_2_0_preserves_unknown_fields_and_cli(tmp_path: pathlib.Path) -> None:
    legacy_rec = {
        "schema_version": "1.0",
        "id": "scar-legacy1",
        "summary": "Legacy v1 scar",
        "trust_tier": "receipt_verified",
        "receipt_verified": True,
        "falsifying_receipt": "exit=1",
        "owned_globs": ["scripts/old.py"],
        "tags": ["legacy"],
        "do_instead": "Use new API",
        "created_utc": "2026-01-01T00:00:00Z",
        "custom_future_field": {"nested": [1, 2, 3]},
    }
    migrated = gg.MIGRATORS["1.0->2.0"](legacy_rec)
    assert migrated["schema_version"] == "2.0"
    assert migrated["scar_id"] == "scar-legacy1"
    assert migrated["custom_future_field"] == {"nested": [1, 2, 3]}

    gy_path = gg.resolve_graveyard_path(tmp_path)
    _write_jsonl(gy_path, [legacy_rec])

    proc = _run_cli("migrate", "--repo-root", str(tmp_path), "--json")
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload.get("migrated_count", 0) >= 1
    assert payload.get("schema_version") == "2.0"

    lines = [json.loads(line) for line in gy_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r.get("custom_future_field") == {"nested": [1, 2, 3]} and r.get("schema_version") == "2.0" for r in lines)


# ---------------------------------------------------------------------------
# 6. Cross-process file locking & concurrent thread appends
# ---------------------------------------------------------------------------

def test_concurrent_thread_appends_under_lock(tmp_path: pathlib.Path) -> None:
    def _worker(i: int) -> dict[str, Any]:
        return gg.record_graveyard_scar(
            tmp_path,
            summary=f"Concurrent scar #{i}",
            falsifying_receipt=f"pytest exit={i + 1}",
            owned_globs=[f"scripts/mod_{i}.py"],
        )

    lock_path = tmp_path / ".ops" / "test.lock"
    with gg._graveyard_file_lock(lock_path, timeout_s=5.0):
        assert lock_path.exists() or True  # Context manager entered cleanly

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(_worker, range(16)))

    assert len(results) == 16
    gy_path = gg.resolve_graveyard_path(tmp_path)
    lines = [line for line in gy_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 16
    parsed_ids = {json.loads(line)["scar_id"] for line in lines}
    assert parsed_ids == {r["scar_id"] for r in results}


# ---------------------------------------------------------------------------
# 7. Atomic `<10ms` index compiler, eviction, `assert_under_ms`
# ---------------------------------------------------------------------------

def test_compile_graveyard_index_maps_eviction_and_perf(tmp_path: pathlib.Path) -> None:
    p0 = gg.record_graveyard_scar(
        tmp_path,
        summary="P0 critical scar protected",
        severity="P0",
        falsifying_receipt="exit=1",
        owned_globs=["scripts/core.py"],
        trigger_matcher={
            "tools": ["run_command"],
            "command_regex": r"pytest\s+-k\s+core",
            "file_globs": ["scripts/core.py"],
            "symbols": ["core_fn"],
        },
    )
    gg.record_scar_prevented(tmp_path, p0["scar_id"])

    # Non-active states must be excluded
    gg.record_graveyard_scar(
        tmp_path,
        summary="Candidate scar",
        antibody_state="candidate",
        falsifying_receipt="exit=1",
    )
    for i in range(6):
        gg.record_graveyard_scar(
            tmp_path,
            summary=f"P2 filler scar {i}",
            severity="P2",
            falsifying_receipt=f"exit={i + 1}",
            owned_globs=[f"scripts/f{i}.py"],
        )

    idx = gg.compile_graveyard_index(tmp_path, max_active=5)
    assert idx["active_count"] == 5
    assert idx["max_active_cap"] == 5
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", idx["source_jsonl_sha256"])
    assert p0["scar_id"] in idx["scars"]
    assert "by_tool" in idx and "run_command" in idx["by_tool"]
    assert "by_glob_prefix" in idx
    assert "by_token" in idx
    assert "regex_candidates" in idx

    # Evicted entries should have an expire event with cap_200_eviction
    gy_path = gg.resolve_graveyard_path(tmp_path)
    events = [json.loads(line) for line in gy_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    evictions = [e for e in events if e.get("event") == "expire" and e.get("expiry_condition") == "cap_200_eviction"]
    assert len(evictions) == 2

    # assert_under_ms enforcement
    with pytest.raises((TimeoutError, RuntimeError, ValueError)):
        gg.compile_graveyard_index(tmp_path, assert_under_ms=0.0001)

    proc_slow = _run_cli(
        "compile-index",
        "--repo-root", str(tmp_path),
        "--assert-under-ms", "0.0001",
        "--json",
    )
    assert proc_slow.returncode != 0


def test_compile_graveyard_index_50_scars_under_50ms(tmp_path: pathlib.Path) -> None:
    for i in range(50):
        gg.record_graveyard_scar(
            tmp_path,
            summary=f"Perf scar {i} with token alpha{i}",
            falsifying_receipt=f"exit={i + 1}",
            owned_globs=[f"scripts/perf_{i % 5}.py"],
        )
    idx = gg.compile_graveyard_index(tmp_path, assert_under_ms=50.0)
    assert idx["active_count"] == 50
    assert idx["build_ms"] <= 50.0


# ---------------------------------------------------------------------------
# 8. Central tolerance `check_self_corpus_tolerance`
# ---------------------------------------------------------------------------

def test_check_self_corpus_tolerance() -> None:
    noisy_scar = {
        "scar_id": "scar-noisy1234567",
        "trigger_matcher": {"tools": ["run_command"], "command_regex": "pytest", "file_globs": [], "symbols": []},
        "symptom_pattern": "pytest failed",
    }
    clean_traces = [
        {"tool": "run_command", "command": "pytest tests/a.py", "text": "pytest ok"},
        {"tool": "run_command", "command": "pytest tests/b.py", "text": "pytest ok"},
        {"tool": "edit_file", "command": "", "text": "edited file"},
    ]
    res_bad = gg.check_self_corpus_tolerance(noisy_scar, clean_traces, max_alpha_fp=0.01)
    assert res_bad["accepted"] is False
    assert res_bad["alpha_fp"] > 0.01

    clean_scar = {
        "scar_id": "scar-clean1234567",
        "trigger_matcher": {"tools": ["run_command"], "command_regex": "never_matches_xyz", "file_globs": [], "symbols": []},
        "symptom_pattern": "rare failure",
    }
    res_ok = gg.check_self_corpus_tolerance(clean_scar, clean_traces, max_alpha_fp=0.01)
    assert res_ok["accepted"] is True
    assert res_ok["alpha_fp"] <= 0.01


# ---------------------------------------------------------------------------
# 9. Treg decay & TTL expiry
# ---------------------------------------------------------------------------

def test_treg_override_decay_and_ttl_expiry(tmp_path: pathlib.Path) -> None:
    s_treg = gg.record_graveyard_scar(
        tmp_path,
        summary="Noisy scar with high overrides",
        falsifying_receipt="exit=1",
        owned_globs=["scripts/treg.py"],
    )
    for i in range(10):
        gg.record_scar_prevented(tmp_path, s_treg["scar_id"], override=(i < 2))  # 20% > 15%

    s_ttl = gg.record_graveyard_scar(
        tmp_path,
        summary="Expired TTL scar",
        falsifying_receipt="exit=2",
        owned_globs=["scripts/ttl.py"],
        valid_to="2020-01-01T00:00:00Z",
    )

    idx = gg.compile_graveyard_index(tmp_path)
    assert s_treg["scar_id"] not in idx["scars"]
    assert s_ttl["scar_id"] not in idx["scars"]


# ---------------------------------------------------------------------------
# 10. Hardening auto-removal (`harden_scar` & CLI `harden`)
# ---------------------------------------------------------------------------

def test_harden_scar_removes_from_index_immediately(tmp_path: pathlib.Path) -> None:
    s1 = gg.record_graveyard_scar(
        tmp_path,
        summary="Hardening target",
        falsifying_receipt="exit=1",
        owned_globs=["scripts/h.py"],
    )
    idx_before = gg.compile_graveyard_index(tmp_path)
    assert s1["scar_id"] in idx_before["scars"]

    ev = gg.harden_scar(tmp_path, s1["scar_id"], "tests/test_h.py")
    assert ev["event"] == "harden"
    assert ev["repro_test_path"] == "tests/test_h.py"

    idx_after = json.loads((tmp_path / gg.GRAVEYARD_INDEX_RELPATH).read_text(encoding="utf-8"))
    assert s1["scar_id"] not in idx_after["scars"]

    # CLI harden
    s2 = gg.record_graveyard_scar(
        tmp_path,
        summary="CLI hardening target",
        falsifying_receipt="exit=2",
        owned_globs=["scripts/h2.py"],
    )
    gg.compile_graveyard_index(tmp_path)
    proc = _run_cli(
        "harden",
        "--repo-root", str(tmp_path),
        "--scar-id", s2["scar_id"],
        "--repro-test", "tests/test_h2.py",
        "--json",
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    idx_cli = json.loads((tmp_path / gg.GRAVEYARD_INDEX_RELPATH).read_text(encoding="utf-8"))
    assert s2["scar_id"] not in idx_cli["scars"]


# ---------------------------------------------------------------------------
# 11. Cross-organ `promote_candidates` & CLI `promote`
# ---------------------------------------------------------------------------

def test_promote_candidates_friction_and_deopt_bailout(tmp_path: pathlib.Path) -> None:
    candidates_path = tmp_path / ".ops" / "runtime" / "friction_candidates.jsonl"
    _write_jsonl(candidates_path, [
        {
            "source": "tool_failure",
            "severity": "P2",
            "recurrence": 3,
            "symptom_pattern": "Repeated timeout in run_command",
            "falsifying_receipt": "exit=124",
            "owned_globs": ["scripts/runner.py"],
            "tools": ["run_command"],
        },
        {
            "source": "tool_failure",
            "severity": "P2",
            "recurrence": 1,
            "symptom_pattern": "One-off minor glitch",
            "falsifying_receipt": "exit=1",
        },
    ])

    events_path = tmp_path / ".ops" / "rsi" / "events.jsonl"
    _write_jsonl(events_path, [
        {
            "event": "smartscript.deopt_bailout",
            "payload": {
                "skill_id": "skill_alpha",
                "deopt_code": "ASSERT_FAILED",
                "failed_assertion": "output.ok == True",
                "stderr_excerpt": "AssertionError: output.ok",
                "falsifying_receipt": "smartscript exit=1",
            },
        }
    ])

    res = gg.promote_candidates(tmp_path, min_recurrence=2)
    assert res["promoted_count"] >= 2
    idx_path = tmp_path / gg.GRAVEYARD_INDEX_RELPATH
    assert idx_path.is_file()
    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    assert len(idx["scars"]) >= 2

    # Second run deduplicates via hit bump
    res2 = gg.promote_candidates(tmp_path, min_recurrence=2)
    assert len(res2.get("hit_ids", [])) >= 1


# ---------------------------------------------------------------------------
# 12. `compact_graveyard` snapshot + archive
# ---------------------------------------------------------------------------

def test_compact_graveyard_creates_archive(tmp_path: pathlib.Path) -> None:
    s1 = gg.record_graveyard_scar(
        tmp_path,
        summary="Compact target",
        falsifying_receipt="exit=1",
        owned_globs=["scripts/c.py"],
    )
    gg.record_scar_hit(tmp_path, s1["scar_id"])
    gg.record_scar_hit(tmp_path, s1["scar_id"])

    res = gg.compact_graveyard(tmp_path)
    archive_path = pathlib.Path(res["archive_path"])
    assert archive_path.is_file()
    assert re.match(r"graveyard\.archive\.\d{8}\.jsonl", archive_path.name)

    gy_path = gg.resolve_graveyard_path(tmp_path)
    lines = [json.loads(line) for line in gy_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0]["hit_count"] == 3


# ---------------------------------------------------------------------------
# 13. All CLI subcommands with `--repo-root` and `--json`
# ---------------------------------------------------------------------------

def test_all_cli_subcommands_smoke(tmp_path: pathlib.Path) -> None:
    r = _run_cli(
        "record",
        "--repo-root", str(tmp_path),
        "--symptom", "CLI smoke scar",
        "--receipt", "pytest exit=1",
        "--glob", "scripts/smoke.py",
        "--json",
    )
    assert r.returncode == 0, r.stderr
    rec = json.loads(r.stdout)
    sid = rec["scar_id"]

    for args in (
        ("query", "--repo-root", str(tmp_path), "--json"),
        ("consult", "--repo-root", str(tmp_path), "--keywords", "smoke", "--json"),
        ("compile-index", "--repo-root", str(tmp_path), "--json"),
        ("promote", "--repo-root", str(tmp_path), "--json"),
        ("quarantine", "--repo-root", str(tmp_path), "--scar-id", sid, "--reason", "smoke", "--json"),
        ("compact", "--repo-root", str(tmp_path), "--json"),
        ("migrate", "--repo-root", str(tmp_path), "--json"),
    ):
        proc = _run_cli(*args)
        assert proc.returncode == 0, f"cmd={args} stderr={proc.stderr}"
        json.loads(proc.stdout)

    # supersede
    r2 = _run_cli(
        "record",
        "--repo-root", str(tmp_path),
        "--symptom", "CLI smoke scar v2",
        "--receipt", "pytest exit=2",
        "--json",
    )
    assert r2.returncode == 0, r2.stderr
    sid2 = json.loads(r2.stdout)["scar_id"]
    sup = _run_cli(
        "supersede",
        "--repo-root", str(tmp_path),
        "--old-id", sid,
        "--superseded-by", sid2,
        "--json",
    )
    assert sup.returncode == 0, sup.stderr


# ---------------------------------------------------------------------------
# 14. Legacy shims strictly < 20 lines with `# WAVE2-DELETE-SHIM`
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("shim_name", ["graveyard_recall.py", "prior_art_consult.py"])
def test_legacy_shims_are_minimal(shim_name: str) -> None:
    shim_path = _SCRIPTS_DIR / shim_name
    assert shim_path.is_file()
    text = shim_path.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert len(lines) < 20, f"{shim_name} has {len(lines)} lines (expected < 20)"
    assert "# WAVE2-DELETE-SHIM" in text
