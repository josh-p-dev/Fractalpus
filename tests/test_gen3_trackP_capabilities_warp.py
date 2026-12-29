"""Behavioral and performance regression tests for Gen-3 Track P-3 capabilities warp.

Covers:
1. fractalpus.live_probes (zero TIMED_OUT/FAILED, honest duration_ms/elapsed_ms,
   no atexit hang on budget overrun, include_network=True safety, genuine warm hook execution)
2. fractalpus.capability_discovery (.worktrees pruning, elapsed_ms receipts,
   security non-leakage, required scar constant import)
3. fractalpus.commands.cli_cells.doctor_caps_cell (cmd_capabilities --verify-live --json
   schema, latency bound, zero section TIMED_OUT)
4. fractalpus.vitals.runner (run_vitals elapsed_ms and check_timings_ms contract)
"""
from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import time
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent


def _assert_nonneg_number(value: Any, label: str) -> float:
    assert isinstance(value, (int, float)) and not isinstance(value, bool), (
        f"{label} must be numeric, got {value!r}"
    )
    fval = float(value)
    assert fval >= 0.0, f"{label} must be >= 0, got {fval}"
    return fval


# ---------------------------------------------------------------------------
# 1. fractalpus.live_probes
# ---------------------------------------------------------------------------


def test_live_probes_default_zero_failures_and_honest_timings() -> None:
    from fractalpus import live_probes

    report = live_probes.run_live_probes(
        repo_root=REPO_ROOT,
        skip_live=False,
        include_network=False,
    )
    summary = report.get("summary") or {}
    assert int(summary.get("TIMED_OUT", 0) or 0) == 0, f"Timed-out probes: {report}"
    assert int(summary.get("FAILED", 0) or 0) == 0, f"Failed probes: {report}"

    probes = report.get("probes") or []
    assert probes, "Expected at least one probe result"
    for row in probes:
        assert row.get("status") not in ("TIMED_OUT", "FAILED"), (
            f"Probe {row.get('id')} returned {row.get('status')}: {row}"
        )
        dur = _assert_nonneg_number(row.get("duration_ms"), f"{row.get('id')}.duration_ms")
        elap = _assert_nonneg_number(row.get("elapsed_ms"), f"{row.get('id')}.elapsed_ms")
        assert abs(dur - elap) < 1e-6, (
            f"Probe {row.get('id')} duration_ms={dur} != elapsed_ms={elap}"
        )


def test_live_probes_no_atexit_hang_on_budget_overrun() -> None:
    """A subprocess running a hanging probe under a tiny global budget must exit promptly."""
    script = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
from fractalpus import live_probes

target_id = "core.bus_contract"
def _hang(repo_root, temp_dir, env, timeout_s):
    time.sleep(30.0)
    return ("LIVE_VERIFIED", None, "")

live_probes._PROBE_RUNNERS[target_id] = _hang
report = live_probes.run_live_probes(
    repo_root=sys.argv[1],
    probe_ids=[target_id],
    global_budget_ms=150,
)
row = report["probes"][0]
assert row["status"] == "TIMED_OUT", f"Expected TIMED_OUT, got {row}"
assert float(row["duration_ms"]) >= 0.0
assert float(row["elapsed_ms"]) >= 0.0
print("OK_NO_HANG")
"""
    t0 = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script, str(REPO_ROOT)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=8.0,
    )
    elapsed_s = time.monotonic() - t0
    assert proc.returncode == 0, f"Subprocess failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "OK_NO_HANG" in proc.stdout
    assert elapsed_s < 5.0, f"Interpreter exit hung too long: {elapsed_s:.2f}s"


def test_live_probes_include_network_reports_honest_statuses() -> None:
    from fractalpus import live_probes

    allowed_statuses = {"LIVE_VERIFIED", "UNAVAILABLE", "FAILED", "TIMED_OUT"}
    report = live_probes.run_live_probes(
        repo_root=REPO_ROOT,
        skip_live=False,
        include_network=True,
    )
    assert report.get("include_network") is True
    probes = report.get("probes") or []
    assert probes, "Expected probe results when include_network=True"

    default_probe_ids = {spec.id for spec in live_probes.PROBE_SPECS}
    network_probes = [
        row
        for row in probes
        if str(row.get("id", "")).startswith(("net.", "network."))
        or str(row.get("id", "")) not in default_probe_ids
    ]
    assert network_probes, (
        "Expected network probe entries when include_network=True; "
        f"got IDs={[p.get('id') for p in probes]}"
    )
    for row in network_probes:
        assert row.get("status") in allowed_statuses, (
            f"Unexpected status for {row.get('id')}: {row.get('status')}"
        )
        _assert_nonneg_number(row.get("duration_ms"), f"{row.get('id')}.duration_ms")
        _assert_nonneg_number(row.get("elapsed_ms"), f"{row.get('id')}.elapsed_ms")


def test_live_probes_warm_hooks_genuinely_block_and_allow() -> None:
    from fractalpus import live_probes

    target_ids = [
        "hook.universal_safety",
        "hook.topology_guard",
        "hook.post_tool_use",
        "hook.symbol_guard",
    ]
    report = live_probes.run_live_probes(
        repo_root=REPO_ROOT,
        skip_live=False,
        include_network=False,
        probe_ids=target_ids,
    )
    by_id = {row["id"]: row for row in report["probes"]}
    for pid in target_ids:
        assert pid in by_id, f"Missing probe result for {pid}"
        assert by_id[pid]["status"] == "LIVE_VERIFIED", (
            f"Expected {pid} to be LIVE_VERIFIED, got {by_id[pid]}"
        )
        _assert_nonneg_number(by_id[pid].get("duration_ms"), f"{pid}.duration_ms")
        _assert_nonneg_number(by_id[pid].get("elapsed_ms"), f"{pid}.elapsed_ms")


# ---------------------------------------------------------------------------
# 2. fractalpus.capability_discovery
# ---------------------------------------------------------------------------


def test_capability_discovery_prunes_worktrees_and_records_timings(tmp_path: Path) -> None:
    from fractalpus import capability_discovery as cd

    # Create a python repo with a rust file ONLY inside .worktrees/.
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    nested_wt = tmp_path / ".worktrees" / "nested"
    nested_wt.mkdir(parents=True)
    (nested_wt / "foo.rs").write_text("fn main() {}\n", encoding="utf-8")

    langs = cd._scan_repo_languages(tmp_path)
    assert not langs.get("rust"), f".worktrees leaked rust into _scan_repo_languages: {langs}"
    assert langs.get("python"), f"Expected python to be detected: {langs}"

    env_report = cd.probe_environment(tmp_path, include_organ_activation=False)
    repo_langs = (env_report.get("repo_signals") or {}).get("languages") or []
    assert "rust" not in repo_langs, (
        f".worktrees leaked rust into probe_environment repo_signals: {repo_langs}"
    )
    _assert_nonneg_number(env_report.get("elapsed_ms"), "probe_environment.elapsed_ms")
    section_timings = env_report.get("section_elapsed_ms")
    assert isinstance(section_timings, dict) and section_timings, (
        f"Expected non-empty section_elapsed_ms dict, got {section_timings!r}"
    )
    for sec_name, sec_ms in section_timings.items():
        _assert_nonneg_number(sec_ms, f"section_elapsed_ms[{sec_name}]")


def test_capability_discovery_security_no_home_or_env_leak(tmp_path: Path) -> None:
    from fractalpus import capability_discovery as cd

    secret_token = "SYNTHETIC_SECRET_VALUE_987654321_DO_NOT_LEAK"
    (tmp_path / ".env").write_text(f"API_KEY={secret_token}\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("print('ok')\n", encoding="utf-8")

    env_report = cd.probe_environment(tmp_path, include_organ_activation=False)
    serialized = json.dumps(env_report)
    assert secret_token not in serialized, "probe_environment leaked .env contents"

    home_str = str(Path.home())
    if len(home_str) > 3:
        assert home_str not in serialized, "probe_environment leaked raw home directory path"
        assert home_str.replace("\\", "/") not in serialized.replace("\\", "/"), (
            "probe_environment leaked normalized home directory path"
        )


def test_capability_discovery_scar_constant_importable() -> None:
    from fractalpus.capability_discovery import (
        FILENAME_TUPLE_PYPROJECT_TOML_REQUIREMENTS_TXT_SETUP_CFG_SETUP_P,
    )

    assert isinstance(FILENAME_TUPLE_PYPROJECT_TOML_REQUIREMENTS_TXT_SETUP_CFG_SETUP_P, tuple)
    assert "pyproject.toml" in FILENAME_TUPLE_PYPROJECT_TOML_REQUIREMENTS_TXT_SETUP_CFG_SETUP_P


# ---------------------------------------------------------------------------
# 3. fractalpus.commands.cli_cells.doctor_caps_cell (cmd_capabilities)
# ---------------------------------------------------------------------------


def test_cmd_capabilities_verify_live_json_contract_and_speed() -> None:
    from fractalpus.commands.cli_cells.doctor_caps_cell import cmd_capabilities

    args = argparse.Namespace(
        repo=str(REPO_ROOT),
        verify_live=True,
        live_network=False,
        json=True,
        out="",
    )
    buf = io.StringIO()
    t0 = time.monotonic()
    with redirect_stdout(buf):
        rc = cmd_capabilities(args)
    wall_s = time.monotonic() - t0

    assert isinstance(rc, int)
    assert wall_s < 10.0, f"cmd_capabilities --verify-live --json took {wall_s:.2f}s (limit 10.0s)"

    payload = json.loads(buf.getvalue())
    for required_key in (
        "live_probes",
        "capability_discovery",
        "wiring_coverage",
        "octopus_ledger_mcp",
        "elapsed_ms",
        "section_elapsed_ms",
    ):
        assert required_key in payload, f"Missing key {required_key!r} in cmd_capabilities JSON"

    _assert_nonneg_number(payload["elapsed_ms"], "cmd_capabilities.elapsed_ms")
    sec_timings = payload["section_elapsed_ms"]
    assert isinstance(sec_timings, dict) and sec_timings, (
        f"Expected non-empty section_elapsed_ms dict, got {sec_timings!r}"
    )
    for sec_name, sec_ms in sec_timings.items():
        _assert_nonneg_number(sec_ms, f"section_elapsed_ms[{sec_name}]")

    for section_key in ("capability_discovery", "wiring_coverage", "octopus_ledger_mcp"):
        sec_obj = payload[section_key]
        assert isinstance(sec_obj, dict), f"{section_key} should be a dict"
        assert sec_obj.get("status") != "TIMED_OUT", (
            f"{section_key} returned TIMED_OUT: {sec_obj}"
        )


# ---------------------------------------------------------------------------
# 4. fractalpus.vitals.runner (run_vitals)
# ---------------------------------------------------------------------------


def test_run_vitals_fast_local_only_records_timings_and_preserves_schema(
    tmp_path: Path,
) -> None:
    from fractalpus.vitals.runner import run_vitals

    report = run_vitals(repo_root=tmp_path, fast_local_only=True)
    for required_key in ("status", "health_state", "checks", "alarms", "elapsed_ms", "check_timings_ms"):
        assert required_key in report, f"Missing key {required_key!r} in run_vitals report"

    _assert_nonneg_number(report["elapsed_ms"], "run_vitals.elapsed_ms")
    timings = report["check_timings_ms"]
    assert isinstance(timings, dict) and timings, (
        f"Expected non-empty check_timings_ms dict, got {timings!r}"
    )
    for check_name, ms in timings.items():
        _assert_nonneg_number(ms, f"check_timings_ms[{check_name}]")

    checks = report["checks"]
    assert isinstance(checks, dict) and checks, "Expected non-empty checks dict"
    assert isinstance(report["alarms"], list)
    # Core checks should have recorded timings.
    expected_core_checks = {"config_keys", "backlog_queue", "compiled_code_guards"}
    present_core = expected_core_checks.intersection(timings.keys())
    assert present_core, (
        f"Expected core check timings in check_timings_ms, got keys={sorted(timings.keys())}"
    )
