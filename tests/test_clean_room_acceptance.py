from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "clean_room_acceptance.py"
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "clean_room"

REQUIRED_REPORT_KEYS = {
    "wheel_version",
    "scenarios",
    "fault_injection_results",
    "live_results",
    "operator_interventions",
    "completion_correctness",
    "wake_liveness",
    "jev_calls_count",
    "tool_bytes_spooled",
    "skipped_count",
    "venv_site_packages_only",
    "env_scrubbed",
    "pip_cache_isolated",
    "plugins_dir_isolated",
    "utf8_no_bom",
    "overall_pass",
    "exit_code",
}


def _load_harness():
    import importlib.util

    spec = importlib.util.spec_from_file_location("clean_room_acceptance", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_cli_help_exits_zero():
    res = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--help"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res.returncode == 0
    assert "--wheel" in res.stdout
    assert "--source-dir" in res.stdout
    assert "--out" in res.stdout
    assert "--strict-release-gate" in res.stdout
    assert "--mode" in res.stdout
    assert "--baseline-json" in res.stdout


def test_utf8_no_bom_helper():
    mod = _load_harness()
    assert mod._utf8_no_bom_bytes(b'{"ok": true}') is True
    assert mod._utf8_no_bom_bytes(b'\xef\xbb\xbf{"ok": true}') is False
    assert mod._utf8_no_bom_bytes(b"\xff\xfe") is False


def test_repo_setup_unborn_existing_and_upgrade(tmp_path: Path):
    mod = _load_harness()

    unborn = tmp_path / "unborn_main"
    mod._init_git_repo(unborn, commit_files=False)
    assert (unborn / ".git").is_dir()
    log_res = subprocess.run(
        ["git", "rev-list", "--count", "HEAD"],
        cwd=str(unborn),
        capture_output=True,
        text=True,
        check=False,
    )
    assert log_res.returncode != 0  # unborn HEAD has no commits

    existing = tmp_path / "existing_repo"
    mod._init_git_repo(existing, commit_files=True)
    assert (existing / "README.md").is_file()
    assert (existing / "src" / "app.py").is_file()
    log_res = subprocess.run(
        ["git", "rev-list", "--count", "HEAD"],
        cwd=str(existing),
        capture_output=True,
        text=True,
        check=False,
    )
    assert log_res.returncode == 0
    assert int(log_res.stdout.strip()) >= 1

    upgrade_fixture = FIXTURES_DIR / "upgrade_case" / ".ops" / "fractalpus.json"
    assert upgrade_fixture.is_file()
    data = json.loads(upgrade_fixture.read_text(encoding="utf-8"))
    assert data["schema_version"] == 0
    assert data["stale_lock"] is True


def test_positive_vs_negative_deliverable_fixtures():
    pos_dir = FIXTURES_DIR / "positive_deliverable"
    neg_dir = FIXTURES_DIR / "negative_deliverable"

    assert (pos_dir / "deliverable.py").is_file()
    assert not (neg_dir / "deliverable.py").exists()

    for fixture_dir in (pos_dir, neg_dir):
        res = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", str(fixture_dir / "tests" / "test_preexisting.py")],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert res.returncode == 0, res.stdout + res.stderr


def _make_fake_run(
    mod,
    *,
    capabilities_ok: bool = True,
    stale_checkout: bool = False,
    jev_ok: bool = True,
    bus_validate_ok: bool = True,
    spool_ok: bool = True,
    smartscript_ok: bool = True,
    wake_ok: bool = True,
    bus_status_ok: bool = True,
    upgrade_rc: int = 0,
    upgrade_doctor_rc: int = 0,
    upgrade_pre_drift: bool = True,
    site_packages_isolated: bool = True,
    nat_init_rc: int = 0,
    nat_cap_rc: int = 0,
):
    state = {
        "upgrade_cap_calls": 0,
        "upgrade_doc_calls": 0,
        "upgrade_lock_seen": None,
    }

    def fake_run(cmd, *, cwd=None, env=None, timeout=120, temp_root=None):
        cmd_str = " ".join(str(c) for c in cmd)
        cwd_str = str(cwd) if cwd is not None else ""
        is_upgrade = ("upgrade_case" in cmd_str) or ("upgrade_case" in cwd_str)
        is_nat = ("naturalistic_repo" in cmd_str) or ("naturalistic_repo" in cwd_str)

        if "-m venv" in cmd_str:
            venv_dir = Path(cmd[-1])
            py = mod._venv_python(venv_dir)
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_text("", encoding="utf-8")
            fp = mod._venv_fractalpus(venv_dir)
            fp.write_text("", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        if "pip install" in cmd_str:
            return subprocess.CompletedProcess(cmd, 0, b"installed", b"")
        if "importlib.metadata" in cmd_str:
            return subprocess.CompletedProcess(cmd, 0, b"2.15.0\n", b"")
        if "-I" in [str(c) for c in cmd] and "fractalpus.__file__" in cmd_str:
            if site_packages_isolated:
                venv_dir = Path(cmd[0]).parent.parent
                fake_init = venv_dir / "Lib" / "site-packages" / "fractalpus" / "__init__.py"
                return subprocess.CompletedProcess(cmd, 0, str(fake_init.resolve()).encode("utf-8"), b"")
            return subprocess.CompletedProcess(cmd, 0, str((REPO_ROOT / "fractalpus" / "__init__.py").resolve()).encode("utf-8"), b"")
        if "sys.prefix" in cmd_str:
            return subprocess.CompletedProcess(cmd, 0, str(REPO_ROOT).encode("utf-8"), b"")
        if len(cmd) > 1 and str(cmd[1]) == "upgrade":
            repo_idx = cmd.index("--repo") + 1
            lock_path = Path(cmd[repo_idx]) / ".ops" / "fractalpus.lock.json"
            if lock_path.is_file():
                state["upgrade_lock_seen"] = json.loads(lock_path.read_text(encoding="utf-8"))
            return subprocess.CompletedProcess(cmd, upgrade_rc, b"{}", b"" if upgrade_rc == 0 else b"upgrade failed")
        if "doctor" in cmd_str and "--json" in cmd_str:
            if is_upgrade:
                state["upgrade_doc_calls"] += 1
                if state["upgrade_doc_calls"] == 1:
                    status = "WARN" if upgrade_pre_drift else "PASS"
                    payload = {"checks": [{"name": "config_lock_sync", "status": status}]}
                    rc = 0
                else:
                    payload = {"checks": [{"name": "config_lock_sync", "status": "PASS"}]}
                    rc = upgrade_doctor_rc
            else:
                payload = {"status": "ok"}
                rc = 0
            if "--out" in cmd:
                out_idx = cmd.index("--out") + 1
                Path(cmd[out_idx]).write_text(json.dumps(payload), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, rc, json.dumps(payload).encode("utf-8"), b"")
        if "capabilities" in cmd_str and "--json" in cmd_str:
            if is_nat:
                payload = {"capabilities": [], "stale_checkout_detected": False}
                if "--out" in cmd:
                    out_idx = cmd.index("--out") + 1
                    Path(cmd[out_idx]).write_text(json.dumps(payload), encoding="utf-8")
                return subprocess.CompletedProcess(cmd, nat_cap_rc, json.dumps(payload).encode("utf-8"), b"" if nat_cap_rc == 0 else b"cap failed")
            if is_upgrade:
                state["upgrade_cap_calls"] += 1
                if state["upgrade_cap_calls"] == 1:
                    payload = {"capabilities": [], "stale_checkout_detected": upgrade_pre_drift}
                else:
                    payload = {"capabilities": [], "stale_checkout_detected": False}
                if "--out" in cmd:
                    out_idx = cmd.index("--out") + 1
                    Path(cmd[out_idx]).write_text(json.dumps(payload), encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, json.dumps(payload).encode("utf-8"), b"")
            if not capabilities_ok:
                return subprocess.CompletedProcess(cmd, 1, b"", b"missing capability")
            payload = {"capabilities": [], "stale_checkout_detected": stale_checkout}
            if "--out" in cmd:
                out_idx = cmd.index("--out") + 1
                Path(cmd[out_idx]).write_text(json.dumps(payload), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, json.dumps(payload).encode("utf-8"), b"")
        if "init" in cmd_str and is_nat:
            return subprocess.CompletedProcess(cmd, nat_init_rc, b"{}", b"" if nat_init_rc == 0 else b"init failed")
        if "jev_gates.audit_done_receipt" in cmd_str:
            if not jev_ok:
                return subprocess.CompletedProcess(cmd, 1, b"", b"jev_gates missing")
            payload = {
                "pos": {
                    "claims_match_receipts": True,
                    "missing_deliverables": [],
                    "reasons": [],
                },
                "neg": {
                    "claims_match_receipts": False,
                    "missing_deliverables": ["src/missing.py"],
                    "reasons": ["missing_deliverables", "claims_mismatch"],
                },
            }
            return subprocess.CompletedProcess(cmd, 0, json.dumps(payload).encode("utf-8"), b"")
        if "bus" in [str(c) for c in cmd] and "validate" in [str(c) for c in cmd]:
            file_arg = ""
            if "--file" in cmd:
                file_arg = str(cmd[cmd.index("--file") + 1])
            if "bus_validate_valid" in file_arg:
                return subprocess.CompletedProcess(cmd, 0 if bus_validate_ok else 1, b"{}", b"")
            if "bus_validate_invalid" in file_arg:
                return subprocess.CompletedProcess(cmd, 1 if bus_validate_ok else 0, b"{}", b"")
            return subprocess.CompletedProcess(cmd, 0 if bus_validate_ok else 1, b"{}", b"")
        if "bus" in [str(c) for c in cmd] and "watch" in [str(c) for c in cmd]:
            return subprocess.CompletedProcess(cmd, 0 if wake_ok else 1, b"{}", b"" if wake_ok else b"watch timeout")
        if "bus" in [str(c) for c in cmd] and "status" in [str(c) for c in cmd]:
            return subprocess.CompletedProcess(cmd, 0 if bus_status_ok else 1, b"{}", b"" if bus_status_ok else b"status error")
        if "filter_tool_output" in cmd_str:
            if not spool_ok:
                return subprocess.CompletedProcess(cmd, 1, b"", b"spool filter missing")
            return subprocess.CompletedProcess(cmd, 0, b'{"action": "passthrough", "bytes_saved_verified": 0, "jev_calls": 0}', b"")
        if "SmartScriptCompiler" in cmd_str:
            if not smartscript_ok:
                return subprocess.CompletedProcess(cmd, 1, b"", b"smartscript missing")
            return subprocess.CompletedProcess(cmd, 0, b'{"compiler_ready": true, "index_type": "dict"}', b"")
        return subprocess.CompletedProcess(cmd, 0, b"{}", b"")

    fake_run.state = state
    return fake_run


def test_report_schema_and_strict_release_gate_mocked(tmp_path: Path):
    mod = _load_harness()
    fake_wheel = tmp_path / "fractalpus-0.0.0-py3-none-any.whl"
    fake_wheel.write_bytes(b"fake-wheel")

    out_graceful = tmp_path / "report_graceful.json"
    with patch.object(mod, "_run", side_effect=_make_fake_run(mod, capabilities_ok=False)):
        rc_graceful = mod.main(["--wheel", str(fake_wheel), "--out", str(out_graceful)])

    raw_graceful = out_graceful.read_bytes()
    assert mod._utf8_no_bom_bytes(raw_graceful)
    report_graceful = json.loads(raw_graceful.decode("utf-8"))
    assert REQUIRED_REPORT_KEYS.issubset(report_graceful.keys())
    assert report_graceful["exit_code"] == rc_graceful

    out_strict = tmp_path / "report_strict.json"
    with patch.object(mod, "_run", side_effect=_make_fake_run(mod, capabilities_ok=False)):
        rc_strict = mod.main(["--wheel", str(fake_wheel), "--out", str(out_strict), "--strict-release-gate"])

    raw_strict = out_strict.read_bytes()
    assert mod._utf8_no_bom_bytes(raw_strict)
    report_strict = json.loads(raw_strict.decode("utf-8"))
    assert REQUIRED_REPORT_KEYS.issubset(report_strict.keys())
    assert rc_strict != 0
    assert report_strict["overall_pass"] is False


def test_tool_output_spooled_filter_gate():
    repo_root_str = str(REPO_ROOT)
    if repo_root_str not in sys.path:
        sys.path.insert(0, repo_root_str)
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import jev_gates  # noqa: F401
    from hooks import tool_output_spooled_filter as f

    small_output = "ok\n" * 100  # < 16KB
    res = f.filter_tool_output(
        small_output,
        threshold_bytes=16384,
        host_supports_output_replacement=False,
    )
    assert res.get("jev_calls", 0) == 0
    assert res.get("bytes_saved_verified", 0) == 0


def test_mode_cli_flags_and_baseline_json(tmp_path: Path):
    mod = _load_harness()
    fake_wheel = tmp_path / "fractalpus-2.15.0-py3-none-any.whl"
    fake_wheel.write_bytes(b"fake-wheel")

    custom_baseline = tmp_path / "baseline_v214.json"
    custom_baseline.write_text(
        json.dumps(
            {
                "version": "2.14.0",
                "control_variables": {
                    "model_config": "custom-tier-routing",
                    "task_id": "nat-custom-002",
                    "task_difficulty": "hard",
                    "resource_budget": {"max_turns": 15, "max_tokens": 50000},
                },
                "telemetry": {
                    "organic_discovery_events": 2,
                    "operator_interventions": 4,
                    "completion_rate": 0.75,
                    "coordination_latency_sec": 18.0,
                    "unnecessary_model_calls": 5,
                    "compiled_skill_reuse_count": 1,
                    "context_and_recovery_events": 2,
                },
            }
        ),
        encoding="utf-8",
    )

    out_mech = tmp_path / "report_mech.json"
    with patch.object(mod, "_run", side_effect=_make_fake_run(mod)):
        rc_mech = mod.main(["--wheel", str(fake_wheel), "--mode", "mechanistic", "--out", str(out_mech)])
    assert rc_mech == 0
    rep_mech = json.loads(out_mech.read_text(encoding="utf-8"))
    assert rep_mech["mode"] == "mechanistic"
    assert rep_mech["mechanistic_results"]["status"] == "passed"
    assert rep_mech["naturalistic_results"]["status"] == "skipped"
    assert rep_mech["comparative_telemetry"] == {}

    out_nat = tmp_path / "report_nat.json"
    with patch.object(mod, "_run", side_effect=_make_fake_run(mod)):
        rc_nat = mod.main(["--wheel", str(fake_wheel), "--mode", "naturalistic", "--out", str(out_nat)])
    assert rc_nat == 0
    rep_nat = json.loads(out_nat.read_text(encoding="utf-8"))
    assert rep_nat["mode"] == "naturalistic"
    assert rep_nat["mechanistic_results"]["status"] == "skipped"
    assert rep_nat["naturalistic_results"]["status"] == "unverified"
    assert rep_nat["naturalistic_results"]["telemetry"]["completion_rate"] == 0.0
    assert rep_nat["comparative_telemetry"]["baseline_version"] == "2.14.0"

    out_both = tmp_path / "report_both.json"
    with patch.object(mod, "_run", side_effect=_make_fake_run(mod)):
        rc_both = mod.main(
            ["--wheel", str(fake_wheel), "--mode", "both", "--baseline-json", str(custom_baseline), "--out", str(out_both)]
        )
    assert rc_both == 0
    rep_both = json.loads(out_both.read_text(encoding="utf-8"))
    assert rep_both["mode"] == "both"
    assert rep_both["mechanistic_results"]["status"] == "passed"
    assert rep_both["naturalistic_results"]["status"] == "unverified"
    assert rep_both["comparative_telemetry"]["control_variables"]["model_config"] == "custom-tier-routing"
    assert rep_both["comparative_telemetry"]["control_variables"]["task_id"] == "nat-custom-002"
    assert rep_both["comparative_telemetry"]["deltas"]["operator_interventions_delta"] == -4


def test_strict_release_gate_fails_on_skip_and_passes_when_all_live(tmp_path: Path):
    mod = _load_harness()
    fake_wheel = tmp_path / "fractalpus-2.15.0-py3-none-any.whl"
    fake_wheel.write_bytes(b"fake-wheel")

    # 1. --strict-release-gate without --live -> live_results has status="skipped" -> MUST fail
    out_no_live = tmp_path / "strict_no_live.json"
    with patch.object(mod, "_run", side_effect=_make_fake_run(mod)):
        rc_no_live = mod.main(["--wheel", str(fake_wheel), "--strict-release-gate", "--out", str(out_no_live)])
    rep_no_live = json.loads(out_no_live.read_text(encoding="utf-8"))
    assert rc_no_live == 1
    assert rep_no_live["gate_passed"] is False
    assert rep_no_live["overall_pass"] is False
    assert rep_no_live["exit_code"] == 1

    # 2. --strict-release-gate --live --mode mechanistic fails when any check fails
    for label, kwargs in [
        ("cap_fail", {"capabilities_ok": False}),
        ("wake_fail", {"wake_ok": False}),
        ("bus_validate_fail", {"bus_validate_ok": False}),
        ("jev_fail", {"jev_ok": False}),
    ]:
        out_fail = tmp_path / f"strict_{label}.json"
        with patch.object(mod, "_run", side_effect=_make_fake_run(mod, **kwargs)):
            rc_fail = mod.main(
                ["--wheel", str(fake_wheel), "--live", "--mode", "mechanistic", "--strict-release-gate", "--out", str(out_fail)]
            )
        rep_fail = json.loads(out_fail.read_text(encoding="utf-8"))
        assert rc_fail != 0, label
        assert rep_fail["gate_passed"] is False, label
        assert rep_fail["overall_pass"] is False, label
        assert rep_fail["exit_code"] != 0, label

    # 3. --strict-release-gate --live --mode mechanistic passes when all mechanistic + wake checks pass
    out_mech_ok = tmp_path / "strict_mech_ok.json"
    with patch.object(mod, "_run", side_effect=_make_fake_run(mod)):
        rc_mech_ok = mod.main(
            ["--wheel", str(fake_wheel), "--live", "--mode", "mechanistic", "--strict-release-gate", "--out", str(out_mech_ok)]
        )
    rep_mech_ok = json.loads(out_mech_ok.read_text(encoding="utf-8"))
    assert rc_mech_ok == 0
    assert rep_mech_ok["gate_passed"] is True
    assert rep_mech_ok["overall_pass"] is True
    assert rep_mech_ok["exit_code"] == 0

    # 4. --strict-release-gate --live --mode both passes when bootstrap + mechanistic + live pass
    # while honestly keeping naturalistic status="unverified" and objective_executed=False
    out_both = tmp_path / "strict_both.json"
    with patch.object(mod, "_run", side_effect=_make_fake_run(mod)):
        rc_both = mod.main(
            ["--wheel", str(fake_wheel), "--live", "--mode", "both", "--strict-release-gate", "--out", str(out_both)]
        )
    rep_both = json.loads(out_both.read_text(encoding="utf-8"))
    assert rc_both == 0
    assert rep_both["gate_passed"] is True
    assert rep_both["overall_pass"] is True
    assert rep_both["naturalistic_results"]["status"] == "unverified"
    assert rep_both["naturalistic_results"]["objective_executed"] is False
    assert rep_both["naturalistic_results"]["bootstrap_verified"] is True

    # 5. --strict-release-gate --live --mode both fails closed when naturalistic bootstrap fails
    out_both_fail = tmp_path / "strict_both_nat_fail.json"
    with patch.object(mod, "_run", side_effect=_make_fake_run(mod, nat_cap_rc=1)):
        rc_both_fail = mod.main(
            ["--wheel", str(fake_wheel), "--live", "--mode", "both", "--strict-release-gate", "--out", str(out_both_fail)]
        )
    rep_both_fail = json.loads(out_both_fail.read_text(encoding="utf-8"))
    assert rc_both_fail == 1
    assert rep_both_fail["gate_passed"] is False
    assert rep_both_fail["overall_pass"] is False
    assert rep_both_fail["naturalistic_results"]["status"] == "failed"

    # 6. --strict-release-gate --live --mode naturalistic still fails closed when unverified
    out_nat = tmp_path / "strict_nat_unverified.json"
    with patch.object(mod, "_run", side_effect=_make_fake_run(mod)):
        rc_nat = mod.main(
            ["--wheel", str(fake_wheel), "--live", "--mode", "naturalistic", "--strict-release-gate", "--out", str(out_nat)]
        )
    rep_nat = json.loads(out_nat.read_text(encoding="utf-8"))
    assert rc_nat == 1
    assert rep_nat["gate_passed"] is False
    assert rep_nat["overall_pass"] is False
    assert rep_nat["naturalistic_results"]["status"] == "unverified"

    # 7. NC-P5-03 broken wheel under --strict-release-gate --live fails cleanly
    broken_wheel = tmp_path / "fractalpus-0.0.0-broken.whl"
    broken_wheel.write_bytes(b"not-a-valid-wheel")
    def _fail_pip_run(cmd, *, cwd=None, env=None, timeout=120, temp_root=None):
        cmd_str = " ".join(str(c) for c in cmd)
        if "pip install" in cmd_str:
            return subprocess.CompletedProcess(cmd, 1, b"", b"ERROR: Invalid wheel")
        return _make_fake_run(mod)(cmd, cwd=cwd, env=env, timeout=timeout, temp_root=temp_root)
    with patch.object(mod, "_run", side_effect=_fail_pip_run):
        with pytest.raises(RuntimeError, match="pip install failed"):
            mod.main(["--wheel", str(broken_wheel), "--live", "--strict-release-gate"])


def test_capabilities_cli_probe_detects_stale_checkout(tmp_path: Path):
    mod = _load_harness()
    fake_wheel = tmp_path / "fractalpus-2.15.0-py3-none-any.whl"
    fake_wheel.write_bytes(b"fake-wheel")

    out_ok = tmp_path / "cap_ok.json"
    with patch.object(mod, "_run", side_effect=_make_fake_run(mod, stale_checkout=False)):
        rc_ok = mod.main(["--wheel", str(fake_wheel), "--live", "--mode", "mechanistic", "--strict-release-gate", "--out", str(out_ok)])
    rep_ok = json.loads(out_ok.read_text(encoding="utf-8"))
    cap_ok = next(r for r in rep_ok["fault_injection_results"] if r["name"] == "capabilities_cli_probe")
    assert rc_ok == 0
    assert cap_ok["status"] == "passed"

    out_stale = tmp_path / "cap_stale.json"
    with patch.object(mod, "_run", side_effect=_make_fake_run(mod, stale_checkout=True)):
        rc_stale = mod.main(["--wheel", str(fake_wheel), "--live", "--mode", "mechanistic", "--strict-release-gate", "--out", str(out_stale)])
    rep_stale = json.loads(out_stale.read_text(encoding="utf-8"))
    cap_stale = next(r for r in rep_stale["fault_injection_results"] if r["name"] == "capabilities_cli_probe")
    assert rc_stale != 0
    assert cap_stale["status"] == "failed"
    assert rep_stale["gate_passed"] is False


def test_upgrade_case_drift_and_failure_modes(tmp_path: Path):
    mod = _load_harness()
    fake_wheel = tmp_path / "fractalpus-2.15.0-py3-none-any.whl"
    fake_wheel.write_bytes(b"fake-wheel")

    # Happy path verifies installed_version="2.14.0" and schema_version="1.0" lock seeding
    runner_ok = _make_fake_run(mod, upgrade_rc=0, upgrade_doctor_rc=0, upgrade_pre_drift=True)
    out_ok = tmp_path / "upg_ok.json"
    with patch.object(mod, "_run", side_effect=runner_ok):
        rc_ok = mod.main(["--wheel", str(fake_wheel), "--live", "--mode", "mechanistic", "--out", str(out_ok)])
    rep_ok = json.loads(out_ok.read_text(encoding="utf-8"))
    upg_ok = next(r for r in rep_ok["fault_injection_results"] if r["name"] == "upgrade_case_detection")
    assert rc_ok == 0
    assert upg_ok["status"] == "passed"
    assert runner_ok.state["upgrade_lock_seen"] is not None
    assert runner_ok.state["upgrade_lock_seen"]["installed_version"] == "2.14.0"
    assert runner_ok.state["upgrade_lock_seen"]["schema_version"] == "1.0"

    # Failure modes
    for label, kwargs in [
        ("upgrade_rc_nonzero", {"upgrade_rc": 1}),
        ("doctor_rc_nonzero", {"upgrade_doctor_rc": 1}),
        ("missing_pre_drift", {"upgrade_pre_drift": False}),
    ]:
        out_fail = tmp_path / f"upg_{label}.json"
        with patch.object(mod, "_run", side_effect=_make_fake_run(mod, **kwargs)):
            rc_fail = mod.main(
                ["--wheel", str(fake_wheel), "--live", "--mode", "mechanistic", "--strict-release-gate", "--out", str(out_fail)]
            )
        rep_fail = json.loads(out_fail.read_text(encoding="utf-8"))
        upg_fail = next(r for r in rep_fail["fault_injection_results"] if r["name"] == "upgrade_case_detection")
        assert rc_fail != 0, label
        assert upg_fail["status"] == "failed", label


def test_wake_liveness_probe_pass_and_fail(tmp_path: Path):
    mod = _load_harness()
    fp_cli = tmp_path / "fractalpus.exe"
    fp_cli.write_text("", encoding="utf-8")

    with patch.object(mod, "_run", side_effect=_make_fake_run(mod, wake_ok=True, bus_status_ok=True)):
        res_ok = mod._run_wake_liveness_probe(fp_cli, temp_root=tmp_path / "wake_ok")
    assert res_ok["status"] == "passed"
    assert res_ok["live"] is True
    assert res_ok["method"] == "bus_watch_done_sentinel"
    assert res_ok["bus_status_rc"] == 0
    assert res_ok["watch_rc"] == 0
    assert res_ok["done_written"] is True
    assert isinstance(res_ok["elapsed_sec"], float)

    with patch.object(mod, "_run", side_effect=_make_fake_run(mod, wake_ok=False, bus_status_ok=True)):
        res_fail = mod._run_wake_liveness_probe(fp_cli, temp_root=tmp_path / "wake_fail")
    assert res_fail["status"] == "failed"
    assert res_fail["live"] is False
    assert res_fail["bus_status_rc"] == 0
    assert res_fail["watch_rc"] != 0


def test_naturalistic_live_mode_honest_unverified_and_failed(tmp_path: Path):
    mod = _load_harness()
    fp_cli = tmp_path / "fractalpus.exe"
    fp_cli.write_text("", encoding="utf-8")
    venv_py = tmp_path / "python.exe"
    venv_py.write_text("", encoding="utf-8")

    with patch.object(mod, "_run", side_effect=_make_fake_run(mod, nat_init_rc=0, nat_cap_rc=0)):
        res_unv = mod.run_naturalistic_acceptance(
            temp_root=tmp_path / "nat_ok",
            wheel_version="2.15.0",
            live=True,
            fp_cli=fp_cli,
            venv_py=venv_py,
        )
    assert res_unv["status"] == "unverified"
    assert res_unv["telemetry"]["completion_rate"] == 0.0
    assert res_unv["bootstrap_verified"] is True
    assert res_unv["objective_executed"] is False

    for label, init_rc, cap_rc in [("init_fail", 1, 0), ("cap_fail", 0, 1)]:
        with patch.object(mod, "_run", side_effect=_make_fake_run(mod, nat_init_rc=init_rc, nat_cap_rc=cap_rc)):
            res_fail = mod.run_naturalistic_acceptance(
                temp_root=tmp_path / f"nat_{label}",
                wheel_version="2.15.0",
                live=True,
                fp_cli=fp_cli,
                venv_py=venv_py,
            )
        assert res_fail["status"] == "failed", label
        assert res_fail["telemetry"]["completion_rate"] == 0.0, label
        assert res_fail["bootstrap_verified"] is False, label
        assert res_fail["objective_executed"] is False, label


def test_report_schema_isolation_fields_and_skipped_count(tmp_path: Path):
    mod = _load_harness()
    fake_wheel = tmp_path / "fractalpus-2.15.0-py3-none-any.whl"
    fake_wheel.write_bytes(b"fake-wheel")

    out_iso = tmp_path / "rep_iso.json"
    with patch.object(mod, "_run", side_effect=_make_fake_run(mod, site_packages_isolated=True)):
        mod.main(["--wheel", str(fake_wheel), "--mode", "mechanistic", "--out", str(out_iso)])
    rep_iso = json.loads(out_iso.read_text(encoding="utf-8"))
    assert REQUIRED_REPORT_KEYS.issubset(rep_iso.keys())
    assert rep_iso["venv_site_packages_only"] is True
    assert rep_iso["env_scrubbed"] is True
    assert rep_iso["pip_cache_isolated"] is True
    assert rep_iso["plugins_dir_isolated"] is True
    assert rep_iso["utf8_no_bom"] is True
    expected_skipped = sum(
        1
        for r in (rep_iso["fault_injection_results"] + rep_iso["live_results"])
        if str(r.get("status", "")).startswith("skipped")
    )
    assert rep_iso["skipped_count"] == expected_skipped

    out_leak = tmp_path / "rep_leak.json"
    with patch.object(mod, "_run", side_effect=_make_fake_run(mod, site_packages_isolated=False)):
        mod.main(["--wheel", str(fake_wheel), "--mode", "mechanistic", "--out", str(out_leak)])
    rep_leak = json.loads(out_leak.read_text(encoding="utf-8"))
    assert rep_leak["venv_site_packages_only"] is False


def test_negative_deliverable_rejection_jev_gates(tmp_path: Path):
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import jev_gates

    present_file = tmp_path / "deliverable.py"
    present_file.write_text("VALUE = 1\n", encoding="utf-8")
    missing_file = tmp_path / "missing_deliverable.py"
    ledger_path = str(tmp_path / "ledger.jsonl")

    pos_receipt = {
        "status": "completed",
        "deliverable_path": str(present_file),
        "pytest_exit_code": 0,
        "tests_passed": 1,
        "tests_failed": 0,
        "expected_deliverables": ["deliverable.py"],
    }
    neg_receipt = {
        "status": "completed",
        "deliverable_path": str(missing_file),
        "tests_passed": 1,
        "tests_failed": 0,
        "expected_deliverables": ["missing_deliverable.py"],
    }

    r_pos = jev_gates.audit_done_receipt(
        pos_receipt,
        expected_deliverables=["deliverable.py"],
        repo_root=str(tmp_path),
        live=False,
        ledger_path=ledger_path,
    )
    r_neg = jev_gates.audit_done_receipt(
        neg_receipt,
        expected_deliverables=["missing_deliverable.py"],
        repo_root=str(tmp_path),
        live=False,
        ledger_path=ledger_path,
    )
    assert isinstance(r_pos, dict)
    assert isinstance(r_neg, dict)
    assert r_pos.get("claims_match_receipts") is True
    assert not r_pos.get("missing_deliverables")
    assert r_neg.get("claims_match_receipts") is False
    assert bool(r_neg.get("reasons"))


def test_naturalistic_acceptance_and_comparative_telemetry_schema(tmp_path: Path):
    mod = _load_harness()
    res = mod.run_naturalistic_acceptance(
        temp_root=tmp_path,
        wheel_version="2.15.0",
        live=False,
    )

    nat_repo = tmp_path / "repos" / "naturalistic_repo"
    assert nat_repo.is_dir()
    assert not (nat_repo / ".ops").exists()

    prompt = res["objective_prompt"]
    assert "fractalpus init" not in prompt.lower()
    assert "fractalpus bus" not in prompt.lower()
    assert "multiply" in prompt

    expected_metrics = {
        "organic_discovery_events",
        "operator_interventions",
        "completion_rate",
        "coordination_latency_sec",
        "unnecessary_model_calls",
        "compiled_skill_reuse_count",
        "context_and_recovery_events",
    }
    assert expected_metrics.issubset(res["telemetry"].keys())

    expected_controls = {"model_config", "task_id", "resource_budget", "repo_template_hash"}
    assert expected_controls.issubset(res["control_variables"].keys())

    comp = res["comparative_telemetry"]
    assert comp["baseline_version"] == "2.14.0"
    assert comp["candidate_version"] == "2.15.0"
    assert comp["control_variables_enforced"] is True
    assert expected_metrics.issubset(comp["baseline"].keys())
    assert expected_metrics.issubset(comp["candidate"].keys())
    assert {
        "operator_interventions_delta",
        "completion_rate_delta",
        "unnecessary_model_calls_delta",
    }.issubset(comp["deltas"].keys())


def test_smartscript_compile_replay_probe_passes_repo_root(tmp_path: Path):
    source = SCRIPT_PATH.read_text(encoding="utf-8")
    assert "build_action_time_capability_index(Path('.').resolve())" in source

    probe = (
        "import json\n"
        "from pathlib import Path\n"
        "from fractalpus.smartscripts.compiler import SmartScriptCompiler\n"
        "from fractalpus.capability_discovery import build_action_time_capability_index\n"
        "c = SmartScriptCompiler(min_verified_runs=1)\n"
        "idx = build_action_time_capability_index(Path('.').resolve())\n"
        "print(json.dumps({'compiler_ready': c is not None, 'index_type': type(idx).__name__}))\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout.strip())
    assert payload["compiler_ready"] is True
    assert payload["index_type"] == "dict"


def test_scrubbed_env_strips_secrets_and_redirects_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mod = _load_harness()
    monkeypatch.setenv("JEV_API_KEY", "secret-should-not-leak")
    monkeypatch.setenv("GH_TOKEN", "ghp_should_not_leak")
    monkeypatch.setenv("FRACTALPUS_CUSTOM_VAR", "leak")
    monkeypatch.setenv("PYTHONPATH", "/host/leak")

    clean = mod._scrubbed_env(temp_root=tmp_path)
    assert "JEV_API_KEY" not in clean
    assert "GH_TOKEN" not in clean
    assert "FRACTALPUS_CUSTOM_VAR" not in clean
    assert "PYTHONPATH" not in clean
    assert clean["PYTHONNOUSERSITE"] == "1"
    assert clean["PYTHONUTF8"] == "1"
    assert clean["HOME"] == str(tmp_path / "home")
    assert clean["USERPROFILE"] == str(tmp_path / "home")
    assert clean["PIP_CACHE_DIR"] == str(tmp_path / "pip_cache")
    assert clean["PIP_DISABLE_PIP_VERSION_CHECK"] == "1"


def test_all_run_calls_pass_temp_root_ast():
    source = SCRIPT_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(SCRIPT_PATH))
    missing: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_run":
            kw_args = {kw.arg: kw.value for kw in node.keywords if kw.arg is not None}
            if "temp_root" not in kw_args:
                missing.append(node.lineno)
            elif isinstance(kw_args["temp_root"], ast.Constant) and kw_args["temp_root"].value is None:
                missing.append(node.lineno)
    assert missing == [], f"_run() calls missing temp_root= at lines: {missing}"


def test_run_missing_executable_returns_127(tmp_path: Path):
    mod = _load_harness()
    res = mod._run([str(tmp_path / "nonexistent_exe.exe")], temp_root=tmp_path)
    assert res.returncode == 127
    assert b"executable_not_found" in res.stderr


def test_hardening_invariants_source_check():
    source = SCRIPT_PATH.read_text(encoding="utf-8")
    assert "--plugins-dir" in source
    assert "fractalpus.lock.json" in source
    assert "installed_version" in source
    assert "--no-cache-dir" in source
    assert "PIP_CACHE_DIR" in source
    assert '"bus", "--help"' not in source
    assert '"bus", "status"' in source
    assert '"bus", "validate"' in source
    assert re.search(r'"bus"\s*,\s*"watch"', source)
    assert "--verify-live" in source
    assert '.get("ok",' not in source
    assert ".get('ok'," not in source
