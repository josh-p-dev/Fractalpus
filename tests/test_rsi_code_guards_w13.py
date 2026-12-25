"""Wave 13 tests for provenance-bearing RSI code guards, graveyard e-values, and org vitals."""
from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import ci_router  # noqa: E402
import graveyard_graph  # noqa: E402
import org_vitals  # noqa: E402
import rsi_propose  # noqa: E402


# ---------------------------------------------------------------------------
# 1. scripts/graveyard_graph.py
# ---------------------------------------------------------------------------


def test_record_graveyard_scar_provenance_fields(tmp_path: Path) -> None:
    rec = graveyard_graph.record_graveyard_scar(
        tmp_path,
        summary="Avoid unguarded retry loop on timeout",
        falsifying_receipt="pytest receipt: exit=1",
        owned_globs=["scripts/rsi_propose.py"],
        tags=["FM-1.3", "retry"],
        repo_scope="Fractalpus",
        target_ast_hash="abc123deadbeef",
        reason="Compiled after 2x repeated timeout",
        expires_utc="2099-01-01T00:00:00Z",
        e_value=2.5,
        quarantined=False,
    )
    assert rec["repo_scope"] == "Fractalpus"
    assert rec["target_ast_hash"] == "abc123deadbeef"
    assert rec["reason"] == "Compiled after 2x repeated timeout"
    assert rec["expires_utc"] == "2099-01-01T00:00:00Z"
    assert rec["e_value"] == 2.5
    assert rec["quarantined"] is False


def test_record_graveyard_scar_defaults_provenance_fields(tmp_path: Path) -> None:
    rec = graveyard_graph.record_graveyard_scar(
        tmp_path,
        summary="Default provenance scar",
        falsifying_receipt="sha256:" + "1" * 64,
    )
    assert rec["repo_scope"] == ""
    assert rec["target_ast_hash"] == ""
    assert rec["reason"] == ""
    assert rec["expires_utc"] is None
    assert rec["e_value"] == 1.0
    assert rec["quarantined"] is False


@pytest.mark.parametrize("bad_expires", ["not-a-date", "2026-13-45T99:99:99Z", "tomorrow"])
def test_record_graveyard_scar_rejects_invalid_expires_utc(tmp_path: Path, bad_expires: str) -> None:
    with pytest.raises(ValueError, match="expires_utc"):
        graveyard_graph.record_graveyard_scar(
            tmp_path,
            summary="Bad expiry scar",
            falsifying_receipt="sha256:" + "2" * 64,
            expires_utc=bad_expires,
        )


@pytest.mark.parametrize("bad_e", [math.nan, math.inf, -math.inf, True, False])
def test_record_graveyard_scar_rejects_non_finite_or_bool_e_value(tmp_path: Path, bad_e: Any) -> None:
    with pytest.raises(ValueError, match="e_value"):
        graveyard_graph.record_graveyard_scar(
            tmp_path,
            summary="Bad e_value scar",
            falsifying_receipt="sha256:" + "3" * 64,
            e_value=bad_e,
        )


def test_compute_ast_hash_determinism_and_invariance(tmp_path: Path) -> None:
    py_a = tmp_path / "mod_a.py"
    py_b = tmp_path / "mod_b.py"
    py_c = tmp_path / "mod_c.py"

    py_a.write_text("def foo(x):\n    # a comment\n    return x + 1\n", encoding="utf-8")
    py_b.write_text("def foo( x ):\n\n    return x+1  # trailing comment\n", encoding="utf-8")
    py_c.write_text("def foo(x):\n    return x + 2\n", encoding="utf-8")

    hash_a = graveyard_graph.compute_ast_hash(py_a)
    hash_b = graveyard_graph.compute_ast_hash(py_b)
    hash_c = graveyard_graph.compute_ast_hash(py_c)

    assert len(hash_a) == 64
    assert hash_a == hash_b
    assert hash_a != hash_c


def test_compute_ast_hash_fallbacks(tmp_path: Path) -> None:
    broken_py = tmp_path / "broken.py"
    broken_bytes = b"def broken(:\n    pass\n"
    broken_py.write_bytes(broken_bytes)
    assert graveyard_graph.compute_ast_hash(broken_py) == hashlib.sha256(broken_bytes).hexdigest()

    text_file = tmp_path / "notes.md"
    text_bytes = b"# Notes\nsome content\n"
    text_file.write_bytes(text_bytes)
    assert graveyard_graph.compute_ast_hash(text_file) == hashlib.sha256(text_bytes).hexdigest()

    missing = tmp_path / "does_not_exist.py"
    assert graveyard_graph.compute_ast_hash(missing) == ""


def test_update_guard_e_value_sequential_fp_and_tp_floor() -> None:
    # Sequential false positives: 1.0 -> 4.0 -> 16.0 -> 64.0 (quarantined at >= 20.0)
    r1 = graveyard_graph.update_guard_e_value(1.0, is_false_positive=True)
    assert r1["previous_e"] == 1.0
    assert r1["e_value"] == 4.0
    assert r1["threshold"] == 20.0
    assert r1["quarantined"] is False
    assert r1["is_false_positive"] is True

    r2 = graveyard_graph.update_guard_e_value(r1["e_value"], is_false_positive=True)
    assert r2["e_value"] == 16.0
    assert r2["quarantined"] is False

    r3 = graveyard_graph.update_guard_e_value(r2["e_value"], is_false_positive=True)
    assert r3["e_value"] == 64.0
    assert r3["quarantined"] is True

    # True positive decays by lr_tp=0.75 and floors at 1.0
    tp1 = graveyard_graph.update_guard_e_value(4.0, is_false_positive=False)
    assert tp1["e_value"] == 3.0
    assert tp1["quarantined"] is False

    tp_floor = graveyard_graph.update_guard_e_value(1.0, is_false_positive=False)
    assert tp_floor["e_value"] == 1.0
    assert tp_floor["quarantined"] is False


def test_quarantine_graveyard_scar_appends_and_materializes(tmp_path: Path) -> None:
    scar = graveyard_graph.record_graveyard_scar(
        tmp_path,
        scar_id="scar-test-quar-1",
        summary="Noisy guard to quarantine",
        falsifying_receipt="sha256:" + "4" * 64,
        owned_globs=["scripts/org_bus.py"],
        tags=["noise"],
        e_value=1.0,
    )
    gy_path = tmp_path / ".ops" / "graveyard.jsonl"
    prior_lines = gy_path.read_text(encoding="utf-8").splitlines()
    assert len(prior_lines) == 1

    ev = graveyard_graph.quarantine_graveyard_scar(
        tmp_path,
        scar["id"],
        reason="Sequential e-value breached threshold",
        e_value=64.0,
    )
    assert ev["event"] == "quarantine"
    assert ev["target_id"] == "scar-test-quar-1"

    after_lines = gy_path.read_text(encoding="utf-8").splitlines()
    assert len(after_lines) == 2
    assert after_lines[0] == prior_lines[0]  # prior line strictly preserved

    materialized = graveyard_graph._materialize_graveyard_scars(gy_path)
    assert len(materialized) == 1
    m = materialized[0]
    assert m["quarantined"] is True
    assert m["status"] == "quarantined"
    assert m["quarantine_reason"] == "Sequential e-value breached threshold"
    assert m["quarantined_utc"]
    assert m["e_value"] == 64.0


def test_quarantine_graveyard_scar_validation_errors(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="scar_id"):
        graveyard_graph.quarantine_graveyard_scar(tmp_path, "", reason="empty id")

    with pytest.raises(ValueError, match="reason"):
        graveyard_graph.quarantine_graveyard_scar(tmp_path, "scar-missing", reason="   ")

    with pytest.raises(ValueError, match="not found"):
        graveyard_graph.quarantine_graveyard_scar(tmp_path, "scar-missing", reason="missing target")


def test_query_active_scars_skips_quarantined_and_expired(tmp_path: Path) -> None:
    graveyard_graph.record_graveyard_scar(
        tmp_path,
        scar_id="scar-active",
        summary="Active valid scar",
        falsifying_receipt="sha256:" + "a" * 64,
        owned_globs=["scripts/org_bus.py"],
        expires_utc="2027-06-01T00:00:00Z",
    )
    graveyard_graph.record_graveyard_scar(
        tmp_path,
        scar_id="scar-expired",
        summary="Expired scar",
        falsifying_receipt="sha256:" + "b" * 64,
        owned_globs=["scripts/org_bus.py"],
        expires_utc="2025-01-01T00:00:00Z",
    )
    graveyard_graph.record_graveyard_scar(
        tmp_path,
        scar_id="scar-quar-flag",
        summary="Quarantined via flag",
        falsifying_receipt="sha256:" + "c" * 64,
        owned_globs=["scripts/org_bus.py"],
        quarantined=True,
    )
    graveyard_graph.record_graveyard_scar(
        tmp_path,
        scar_id="scar-quar-event",
        summary="Quarantined via event",
        falsifying_receipt="sha256:" + "d" * 64,
        owned_globs=["scripts/org_bus.py"],
    )
    graveyard_graph.quarantine_graveyard_scar(
        tmp_path,
        "scar-quar-event",
        reason="FP burst",
        e_value=24.0,
    )

    active = graveyard_graph.query_active_scars(
        tmp_path,
        owned_globs=["scripts/org_bus.py"],
        now_utc="2026-06-01T00:00:00Z",
        limit=10,
    )
    ids = [s["id"] for s in active]
    assert ids == ["scar-active"]


# ---------------------------------------------------------------------------
# 2. scripts/rsi_propose.py
# ---------------------------------------------------------------------------


def test_compile_code_guards_builtin_and_deduplication() -> None:
    # Empty findings still includes built-in guard with full provenance & expiry schema
    empty_guards = rsi_propose.compile_code_guards([], repo_root=REPO_ROOT, now_utc="2026-06-01T00:00:00Z")
    assert len(empty_guards) == 1
    builtin = empty_guards[0]
    required_fields = {
        "guard_id",
        "name",
        "mast_code",
        "repo_scope",
        "target_path",
        "target_ast_hash",
        "reason",
        "expires_utc",
        "e_value",
        "quarantined",
        "status",
    }
    assert required_fields.issubset(builtin.keys())
    assert builtin["guard_id"] == "guard_impacted_test_coverage"
    assert builtin["status"] == "active"
    assert builtin["quarantined"] is False
    assert builtin["e_value"] == 1.0
    assert builtin["expires_utc"] == "2026-07-01T00:00:00Z"

    # Recurring findings with same (mast_code, signature.lower()) are deduplicated
    findings = [
        {
            "mast_code": "FM-1.3",
            "category": "STALL_OR_REPEATED_ERROR",
            "signature": "ci_timeout:flake",
            "title": "CI timeout flake",
            "frequency": 3,
        },
        {
            "mast_code": "fm-1.3",
            "category": "STALL_OR_REPEATED_ERROR",
            "signature": "CI_TIMEOUT:FLAKE",
            "title": "Duplicate casing",
            "frequency": 1,
        },
        {
            "mast_code": "FM-2.4",
            "category": "MISSING_METADATA",
            "signature": "missing_meta:model",
            "title": "Missing model metadata",
            "frequency": 2,
        },
    ]
    guards = rsi_propose.compile_code_guards(findings, repo_root=REPO_ROOT, now_utc="2026-06-01T00:00:00Z")
    assert len(guards) == 3  # 1 built-in + 2 unique findings
    for g in guards:
        assert required_fields.issubset(g.keys())
        assert g["status"] == "active"


@pytest.mark.parametrize(
    ("pr", "changed_file"),
    [
        ("#279", "scripts/org_bus.py"),
        ("#280", "scripts/fractalpus_cli.py"),
        ("#287", "hooks/fractal_topology_guard.py"),
    ],
)
def test_guard_impacted_test_coverage_catches_missed_tests_under_50ms(pr: str, changed_file: str) -> None:
    res = rsi_propose.guard_impacted_test_coverage(
        [changed_file],
        repo_root=REPO_ROOT,
        tested_files=[],
    )
    assert res["passed"] is False, f"{pr} ({changed_file}) should fail when no tests are covered"
    assert res["missing_tests"], f"{pr} should report missing impacted tests"
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert res["elapsed_ms"] < 50.0, f"{pr} exceeded 50ms budget: {res['elapsed_ms']}ms"


def test_guard_impacted_test_coverage_passes_via_full_matrix_receipts(tmp_path: Path) -> None:
    # 1. Explicit tested_files="tests"
    r1 = rsi_propose.guard_impacted_test_coverage(
        ["scripts/org_bus.py"],
        repo_root=REPO_ROOT,
        tested_files=["tests"],
    )
    assert r1["passed"] is True
    assert r1["missing_tests"] == []

    # 2. DONE.json with "pytest -q tests"
    done_cmd = tmp_path / "done_cmd.json"
    done_cmd.write_text(
        json.dumps({"verification_commands": ["pytest -q tests"]}),
        encoding="utf-8",
    )
    r2 = rsi_propose.guard_impacted_test_coverage(
        ["scripts/fractalpus_cli.py"],
        repo_root=REPO_ROOT,
        done_paths=[done_cmd],
    )
    assert r2["passed"] is True

    # 3. DONE.json with full_matrix_passed: True
    done_flag = tmp_path / "done_flag.json"
    done_flag.write_text(
        json.dumps({"full_matrix_passed": True}),
        encoding="utf-8",
    )
    r3 = rsi_propose.guard_impacted_test_coverage(
        ["hooks/fractal_topology_guard.py"],
        repo_root=REPO_ROOT,
        done_paths=[done_flag],
    )
    assert r3["passed"] is True


def test_guard_impacted_test_coverage_passes_via_specific_test_filenames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ci_router,
        "select_impacted_tests",
        lambda _root, _changed: {
            "pytest_targets": ["tests/test_alpha.py", "tests/test_beta.py"],
            "full_matrix_required": False,
        },
    )

    # Covered via tested_files
    r_pass = rsi_propose.guard_impacted_test_coverage(
        ["scripts/foo.py"],
        repo_root=tmp_path,
        tested_files=["tests/test_alpha.py", "test_beta.py"],
    )
    assert r_pass["passed"] is True
    assert r_pass["missing_tests"] == []

    # Covered via DONE.json
    done = tmp_path / "DONE.json"
    done.write_text(
        json.dumps({"tests": ["tests/test_alpha.py"], "checks": ["pytest -q tests/test_beta.py"]}),
        encoding="utf-8",
    )
    r_done = rsi_propose.guard_impacted_test_coverage(
        ["scripts/foo.py"],
        repo_root=tmp_path,
        done_paths=[done],
    )
    assert r_done["passed"] is True

    # Missing one test fails
    r_miss = rsi_propose.guard_impacted_test_coverage(
        ["scripts/foo.py"],
        repo_root=tmp_path,
        tested_files=["tests/test_alpha.py"],
    )
    assert r_miss["passed"] is False
    assert r_miss["missing_tests"] == ["tests/test_beta.py"]


def test_run_prepush_guards_filters_quarantined_and_expired() -> None:
    guards = [
        {
            "guard_id": "guard_impacted_test_coverage",
            "name": "guard_impacted_test_coverage",
            "mast_code": "FM-3.3",
            "check_type": "impacted_test_coverage",
            "expires_utc": "2099-01-01T00:00:00Z",
            "e_value": 1.0,
            "quarantined": False,
            "status": "active",
        },
        {
            "guard_id": "guard_quar_evalue",
            "e_value": 20.0,
            "quarantined": False,
            "status": "active",
            "expires_utc": "2099-01-01T00:00:00Z",
        },
        {
            "guard_id": "guard_quar_flag",
            "e_value": 1.0,
            "quarantined": True,
            "status": "active",
            "expires_utc": "2099-01-01T00:00:00Z",
        },
        {
            "guard_id": "guard_quar_status",
            "e_value": 1.0,
            "quarantined": False,
            "status": "quarantined",
            "expires_utc": "2099-01-01T00:00:00Z",
        },
        {
            "guard_id": "guard_expired",
            "e_value": 1.0,
            "quarantined": False,
            "status": "active",
            "expires_utc": "2020-01-01T00:00:00Z",
        },
    ]

    res = rsi_propose.run_prepush_guards(
        ["scripts/org_bus.py"],
        repo_root=REPO_ROOT,
        tested_files=[],
        guards=guards,
        now_utc="2026-06-01T00:00:00Z",
    )
    assert res["passed"] is False
    assert res["guards_evaluated"] == 1
    assert res["guards_quarantined"] == 3
    assert res["guards_expired"] == 1
    assert len(res["violations"]) == 1
    assert len(res["results"]) == 1
    assert isinstance(res["impacted_tests"], list) and len(res["impacted_tests"]) >= 1
    assert isinstance(res["elapsed_ms"], float)


def test_cli_run_guards_exit_codes(capsys: pytest.CaptureFixture[str]) -> None:
    rc_fail = rsi_propose.main([
        "--run-guards",
        "--repo-root",
        str(REPO_ROOT),
        "--changed-files",
        "scripts/org_bus.py",
    ])
    out_fail = json.loads(capsys.readouterr().out)
    assert rc_fail == 1
    assert out_fail["passed"] is False

    rc_pass = rsi_propose.main([
        "--run-guards",
        "--repo-root",
        str(REPO_ROOT),
        "--changed-files",
        "scripts/org_bus.py",
        "--tested-files",
        "tests",
    ])
    out_pass = json.loads(capsys.readouterr().out)
    assert rc_pass == 0
    assert out_pass["passed"] is True


def test_cli_harvest_friction_writes_receipt(tmp_path: Path) -> None:
    ops_run = tmp_path / "run_001"
    ops_run.mkdir()
    (ops_run / "DONE.json").write_text(
        json.dumps({"slot": "w13_a", "status": "completed"}),  # missing required keys -> event
        encoding="utf-8",
    )
    out_receipt = tmp_path / "harvest_receipt.json"

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(SCRIPTS_DIR / "rsi_propose.py"),
            "--harvest-friction",
            str(ops_run),
            "--repo-root",
            str(REPO_ROOT),
            "--out-receipt",
            str(out_receipt),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert out_receipt.is_file()
    receipt = json.loads(out_receipt.read_text(encoding="utf-8"))
    replays = receipt["counterfactual_replays"]
    assert {r["pr"] for r in replays} == {"#279", "#280", "#287"}
    assert receipt["all_would_bounce"] is True
    assert isinstance(receipt["all_under_50ms"], bool)
    for r in replays:
        assert isinstance(r["under_50ms"], bool)
        assert isinstance(r["elapsed_ms"], (int, float)) and r["elapsed_ms"] >= 0.0
        if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
            assert r["elapsed_ms"] < 50.0


def test_get_compiled_guards_vitals_counts_scars(tmp_path: Path) -> None:
    graveyard_graph.record_graveyard_scar(
        tmp_path,
        scar_id="s-active",
        summary="Active scar",
        falsifying_receipt="sha256:" + "e" * 64,
        expires_utc="2099-01-01T00:00:00Z",
    )
    graveyard_graph.record_graveyard_scar(
        tmp_path,
        scar_id="s-quar",
        summary="Quarantined scar",
        falsifying_receipt="sha256:" + "f" * 64,
        quarantined=True,
    )
    graveyard_graph.record_graveyard_scar(
        tmp_path,
        scar_id="s-exp",
        summary="Expired scar",
        falsifying_receipt="sha256:" + "0" * 64,
        expires_utc="2020-01-01T00:00:00Z",
    )

    vitals = rsi_propose.get_compiled_guards_vitals(
        repo_root=tmp_path,
        now_utc="2026-06-01T00:00:00Z",
    )
    assert vitals["status"] == "healthy"
    assert vitals["built_in_guards"] == ["guard_impacted_test_coverage"]
    assert vitals["quarantined_count"] == 1
    assert vitals["expired_count"] == 1
    # built-in guard is always active; active scars may not carry explicit status="active"
    assert vitals["active_count"] >= 1
    assert isinstance(vitals["detail"], str) and vitals["detail"]


# ---------------------------------------------------------------------------
# 3. scripts/org_vitals.py
# ---------------------------------------------------------------------------


def test_count_astra_receipts_discovers_across_locations_and_filters_invalid(tmp_path: Path) -> None:
    now = time.time()
    repo = tmp_path / "myrepo"
    ops_dir = repo / ".ops"
    runs_dir = ops_dir / "runs" / "2026-12-20"
    extra_dir = tmp_path / "extra_receipts"
    sibling_runs = tmp_path / "myrepo-ops" / "runs" / "2026-12-20"

    for d in (ops_dir, runs_dir, extra_dir, sibling_runs):
        d.mkdir(parents=True, exist_ok=True)

    # 1. Valid in .ops/
    (ops_dir / "astra_audit_1.json").write_text(
        json.dumps({"status": "passed", "ts": now}), encoding="utf-8"
    )
    # 2. Valid in nested .ops/runs/
    (runs_dir / "astra_audit_2.json").write_text(
        json.dumps({"verdict": "approved", "ts": now}), encoding="utf-8"
    )
    # 3. Valid in extra_dirs
    (extra_dir / "astra_audit_3.json").write_text(
        json.dumps({"passes_used": 1, "ts": now}), encoding="utf-8"
    )
    # 4. Valid in sibling *-ops/runs
    (sibling_runs / "astra_audit_4.json").write_text(
        json.dumps({"status": "completed", "ts": now}), encoding="utf-8"
    )

    # Invalid receipts (must be ignored)
    (ops_dir / "astra_audit_dry.json").write_text(
        json.dumps({"status": "passed", "dry_run": True, "ts": now}), encoding="utf-8"
    )
    (ops_dir / "astra_audit_skip.json").write_text(
        json.dumps({"status": "skipped", "ts": now}), encoding="utf-8"
    )
    (ops_dir / "astra_audit_stale.json").write_text(
        json.dumps({"status": "passed", "ts": now - 100000.0}), encoding="utf-8"
    )

    count = org_vitals._count_astra_receipts(
        ops_dir,
        now_ts=now,
        max_age_s=86400.0,
        extra_dirs=[extra_dir],
    )
    assert count == 4


def test_check_astra_coverage_proportional_effort_honesty(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()

    # proportional_effort=True -> advisory
    chk_prop, alarms_prop = org_vitals._check_astra_coverage(
        ops_dir,
        "full-effort",
        proportional_effort=True,
    )
    assert chk_prop["status"] == "advisory"
    assert chk_prop["required"] is False
    assert len(alarms_prop) == 1
    assert alarms_prop[0]["code"] == "ASTRA_COVERAGE_ADVISORY"
    assert alarms_prop[0]["severity"] == "advisory"

    # ephemeral_worktree=True -> advisory
    chk_eph, alarms_eph = org_vitals._check_astra_coverage(
        ops_dir,
        "overdrive",
        ephemeral_worktree=True,
    )
    assert chk_eph["status"] == "advisory"
    assert chk_eph["required"] is False
    assert alarms_eph[0]["code"] == "ASTRA_COVERAGE_ADVISORY"
    assert alarms_eph[0]["severity"] == "advisory"

    # explicitly_non_proportional=True overrides proportional_effort & ephemeral_worktree -> alarm
    chk_nonprop, alarms_nonprop = org_vitals._check_astra_coverage(
        ops_dir,
        "full-effort",
        proportional_effort=True,
        ephemeral_worktree=True,
        explicitly_non_proportional=True,
    )
    assert chk_nonprop["status"] == "alarm"
    assert chk_nonprop["required"] is True
    assert alarms_nonprop[0]["code"] == "SUBSYSTEM_DORMANT"
    assert alarms_nonprop[0]["severity"] == "alarm"

    # Neither proportional nor ephemeral -> alarm
    chk_default, alarms_default = org_vitals._check_astra_coverage(
        ops_dir,
        "high",
    )
    assert chk_default["status"] == "alarm"
    assert chk_default["required"] is True
    assert alarms_default[0]["code"] == "SUBSYSTEM_DORMANT"
    assert alarms_default[0]["severity"] == "alarm"


def test_run_vitals_includes_compiled_code_guards(tmp_path: Path) -> None:
    cfg = tmp_path / "fractalpus.json"
    cfg.write_text(
        json.dumps({"jev": {"enabled": False}, "gear_state": {"active_gear": "cruise"}}),
        encoding="utf-8",
    )
    report = org_vitals.run_vitals(
        repo_root=tmp_path,
        config_path=cfg,
        fast_local_only=True,
    )
    assert "compiled_code_guards" in report["checks"]
    ccg = report["checks"]["compiled_code_guards"]
    assert ccg["status"] == "healthy"
    assert isinstance(ccg["active_count"], int) and ccg["active_count"] >= 1
    assert "guard_impacted_test_coverage" in ccg["built_in_guards"]
