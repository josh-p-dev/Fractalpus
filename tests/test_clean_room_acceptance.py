from __future__ import annotations

import json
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


def test_report_schema_and_strict_release_gate_mocked(tmp_path: Path):
    mod = _load_harness()
    fake_wheel = tmp_path / "fractalpus-0.0.0-py3-none-any.whl"
    fake_wheel.write_bytes(b"fake-wheel")

    def fake_run(cmd, *, cwd=None, env=None, timeout=120, temp_root=None):
        cmd_str = " ".join(str(c) for c in cmd)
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
        if "import fractalpus" in cmd_str:
            return subprocess.CompletedProcess(cmd, 0, b"0.0.0-test\n", b"")
        if "os.path.dirname(fractalpus.__file__)" in cmd_str:
            return subprocess.CompletedProcess(cmd, 0, str(REPO_ROOT / "fractalpus").encode("utf-8"), b"")
        if "doctor --json --out" in cmd_str:
            out_idx = cmd.index("--out") + 1
            Path(cmd[out_idx]).write_text('{"status": "ok"}', encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, b"{}", b"")
        if "capabilities --json --out" in cmd_str:
            return subprocess.CompletedProcess(cmd, 1, b"", b"missing capability")
        return subprocess.CompletedProcess(cmd, 0, b"{}", b"")

    out_graceful = tmp_path / "report_graceful.json"
    with patch.object(mod, "_run", side_effect=fake_run):
        rc_graceful = mod.main(["--wheel", str(fake_wheel), "--out", str(out_graceful)])

    raw_graceful = out_graceful.read_bytes()
    assert mod._utf8_no_bom_bytes(raw_graceful)
    report_graceful = json.loads(raw_graceful.decode("utf-8"))
    assert REQUIRED_REPORT_KEYS.issubset(report_graceful.keys())
    assert report_graceful["exit_code"] == rc_graceful

    out_strict = tmp_path / "report_strict.json"
    with patch.object(mod, "_run", side_effect=fake_run):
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


def _make_fake_run(mod, *, capabilities_ok: bool = True, jev_ok: bool = True, spool_ok: bool = True, smartscript_ok: bool = True):
    def fake_run(cmd, *, cwd=None, env=None, timeout=120, temp_root=None):
        cmd_str = " ".join(str(c) for c in cmd)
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
        if "sys.prefix" in cmd_str:
            return subprocess.CompletedProcess(cmd, 0, str(REPO_ROOT).encode("utf-8"), b"")
        if "capabilities --json --out" in cmd_str:
            if not capabilities_ok:
                return subprocess.CompletedProcess(cmd, 1, b"", b"missing capability")
            out_idx = cmd.index("--out") + 1
            Path(cmd[out_idx]).write_text('{"capabilities": []}', encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, b"{}", b"")
        if "jev_gates.audit_done_receipt" in cmd_str:
            if not jev_ok:
                return subprocess.CompletedProcess(cmd, 1, b"", b"jev_gates missing")
            if "positive_passed" in cmd_str:
                return subprocess.CompletedProcess(cmd, 0, b'{"positive_passed": true, "negative_rejected": true}', b"")
            return subprocess.CompletedProcess(cmd, 0, b'{"pos": {"ok": true}, "neg": {"ok": false}}', b"")
        if "filter_tool_output" in cmd_str:
            if not spool_ok:
                return subprocess.CompletedProcess(cmd, 1, b"", b"spool filter missing")
            return subprocess.CompletedProcess(cmd, 0, b'{"action": "passthrough", "bytes_saved_verified": 0, "jev_calls": 0}', b"")
        if "SmartScriptCompiler" in cmd_str:
            if not smartscript_ok:
                return subprocess.CompletedProcess(cmd, 1, b"", b"smartscript missing")
            return subprocess.CompletedProcess(cmd, 0, b'{"compiler_ready": true, "index_type": "dict"}', b"")
        return subprocess.CompletedProcess(cmd, 0, b"{}", b"")

    return fake_run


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
    assert rc_no_live != 0
    assert rep_no_live["gate_passed"] is False
    assert rep_no_live["overall_pass"] is False
    assert rep_no_live["exit_code"] != 0

    # 2. --strict-release-gate with --live, but a fault check fails/skips -> MUST fail
    out_cap_fail = tmp_path / "strict_cap_fail.json"
    with patch.object(mod, "_run", side_effect=_make_fake_run(mod, capabilities_ok=False)):
        rc_cap_fail = mod.main(["--wheel", str(fake_wheel), "--live", "--strict-release-gate", "--out", str(out_cap_fail)])
    rep_cap_fail = json.loads(out_cap_fail.read_text(encoding="utf-8"))
    assert rc_cap_fail != 0
    assert rep_cap_fail["gate_passed"] is False
    assert rep_cap_fail["overall_pass"] is False
    assert rep_cap_fail["exit_code"] != 0

    # 3. --strict-release-gate with --live and all checks passing -> MUST pass
    out_all_ok = tmp_path / "strict_all_ok.json"
    with patch.object(mod, "_run", side_effect=_make_fake_run(mod)):
        rc_all_ok = mod.main(["--wheel", str(fake_wheel), "--live", "--strict-release-gate", "--out", str(out_all_ok)])
    rep_all_ok = json.loads(out_all_ok.read_text(encoding="utf-8"))
    assert rc_all_ok == 0
    assert rep_all_ok["gate_passed"] is True
    assert rep_all_ok["overall_pass"] is True
    assert rep_all_ok["exit_code"] == 0


def test_negative_deliverable_rejection_jev_gates(tmp_path: Path):
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import jev_gates

    present_file = tmp_path / "deliverable.py"
    present_file.write_text("VALUE = 1\n", encoding="utf-8")
    missing_file = tmp_path / "missing_deliverable.py"

    pos_receipt = {
        "status": "done",
        "deliverables": [str(present_file)],
        "tests_passed": True,
        "verified_files": [str(present_file)],
    }
    neg_receipt = {
        "status": "done",
        "deliverables": [str(missing_file)],
        "tests_passed": True,
        "verified_files": [],
    }

    r_pos = jev_gates.audit_done_receipt(pos_receipt, live=False)
    r_neg = jev_gates.audit_done_receipt(neg_receipt, live=False)
    assert isinstance(r_pos, dict)
    assert isinstance(r_neg, dict)
    assert r_neg.get("ok", False) is False
    assert r_neg.get("claims_match_receipts", False) is False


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


def test_hardening_invariants_source_check():
    source = SCRIPT_PATH.read_text(encoding="utf-8")
    assert "--plugins-dir" in source
    assert "fractalpus.lock.json" in source
    assert '"bus", "--help"' not in source
    assert '"bus", "status"' in source


