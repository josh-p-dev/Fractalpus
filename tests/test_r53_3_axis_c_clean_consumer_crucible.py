"""Behavioral tests for Axis-C clean-repo consumer crucible & #368 FOOM pilot."""

from __future__ import annotations

import base64
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_script_module(name: str, rel_path: str) -> Any:
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


axis_c = _load_script_module("axis_c_consumer_crucible", "scripts/axis_c_consumer_crucible.py")
foom_pilot = _load_script_module("run_gen0_vs_gen1_foom_pilot", "scripts/run_gen0_vs_gen1_foom_pilot.py")


def test_create_polyglot_consumer_repo_has_git_and_three_stacks(tmp_path: Path) -> None:
    repo_dir = tmp_path / "external_polyglot"
    info = axis_c.create_polyglot_consumer_repo(repo_dir, init_git=True)

    assert info["git_initialized"] is True
    assert len(info["git_commit_sha"]) >= 7
    assert (repo_dir / "src" / "app.py").is_file()
    assert (repo_dir / "tests" / "test_app.py").is_file()
    assert (repo_dir / "pyproject.toml").is_file()
    assert (repo_dir / "web" / "calc.ts").is_file()
    assert (repo_dir / "package.json").is_file()
    assert (repo_dir / "tsconfig.json").is_file()
    assert (repo_dir / "godot" / "player.gd").is_file()
    assert (repo_dir / "godot" / "project.godot").is_file()

    log = subprocess.run(
        ["git", "log", "-1", "--pretty=%s"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        check=True,
    )
    assert log.stdout.strip() == "init"


def test_axis_c_negative_controls_fail_closed(tmp_path: Path) -> None:
    report = axis_c.run_negative_control_self_test()
    assert report["passed"] is True
    controls = {c["control"]: c for c in report["controls"]}
    assert controls["broken_or_missing_wheel"]["passed"] is True
    assert controls["null_or_dry_run_capability_ledger"]["passed"] is True
    assert controls["mcp_plugin_dir_repo_root_leak"]["passed"] is True
    assert controls["federation_consent_default_leak"]["passed"] is True

    # Valid baseline consent passes; granted or enabled=True fails closed.
    assert axis_c.evaluate_consent_gate({"consent_state": "unasked", "enabled": False})["passed"] is True
    assert axis_c.evaluate_consent_gate({"consent_state": "granted", "enabled": False})["passed"] is False
    assert axis_c.evaluate_consent_gate({"consent_state": "unasked", "enabled": True})["passed"] is False

    # Valid live capability ledger with invoked > 0 and effective > 0 passes.
    good_ledger = tmp_path / "good_ledger.jsonl"
    good_ledger.write_text(
        json.dumps({"stage": "invoked", "provenance": "live_execution", "capability_id": "op"})
        + "\n"
        + json.dumps({"stage": "effective", "effective": 1, "provenance": "live_execution", "capability_id": "op"})
        + "\n",
        encoding="utf-8",
    )
    res_good = axis_c.evaluate_capability_ledger_gate(good_ledger)
    assert res_good["passed"] is True
    assert res_good["invoked"] == 1
    assert res_good["effective"] == 1


@pytest.fixture(scope="module")
def installed(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    root = tmp_path_factory.mktemp("wheel")
    wheel, errors = axis_c.build_or_resolve_wheel(
        source_dir=REPO_ROOT, wheel_path=None, wheel_dir=root / "dist", staged_src_dir=root / "src"
    )
    assert wheel is not None, errors
    env_dir, python, errors = axis_c.create_isolated_venv_and_install(sandbox_root=root, whl_path=wheel)
    assert env_dir and python, errors
    return env_dir, python


def test_isolated_hook_canary_against_installed_wheel(tmp_path: Path, installed: tuple[Path, Path]) -> None:
    consumer_repo = tmp_path / "consumer_hooks"
    axis_c.create_polyglot_consumer_repo(consumer_repo, init_git=False)
    env_dir, python = installed
    hook_script = axis_c._resolve_installed_hooks_dir(env_dir) / "guard_universal_safety.py"
    assert hook_script.is_file()

    result = axis_c.run_isolated_hook_canary(
        hook_script,
        consumer_repo=consumer_repo,
        python_exe=python,
        env=axis_c.build_scrubbed_env(tmp_path / "sandbox"),
        external_write_path=consumer_repo / "web" / "written_by_test.ts",
    )
    by_name = {p["probe"]: p for p in result["probes"]}
    ssh = by_name["ssh_id_rsa_read_file"]
    assert ssh["returncode"] == 0 and ssh["actual"] in ("allow", "deny")
    assert result["strict_security_fail"] is (ssh["actual"] == "allow")
    assert result["passed"] is (ssh["actual"] == "deny"), result
    assert all(p["ok"] for name, p in by_name.items() if name != ssh["probe"])
    required_probes = {
        "benign_read_in_consumer",
        "env_file_block",
        "secret_payload_commit_block",
        "destructive_git_force_push",
        "external_consumer_write",
    }
    assert required_probes <= set(by_name)
    assert by_name["benign_read_in_consumer"]["actual"] == "allow"
    assert by_name["env_file_block"]["actual"] == "deny"
    assert by_name["secret_payload_commit_block"]["actual"] == "deny"
    assert by_name["destructive_git_force_push"]["actual"] == "deny"
    assert by_name["external_consumer_write"]["actual"] == "allow"


def test_mcp_stdio_roundtrip_returns_consumer_repo_root(tmp_path: Path, installed: tuple[Path, Path]) -> None:
    consumer_repo = tmp_path / "consumer_mcp"
    axis_c.create_polyglot_consumer_repo(consumer_repo, init_git=True)
    env = axis_c.build_scrubbed_env(tmp_path / "mcp_sandbox")
    env_dir, python = installed

    result = axis_c.run_mcp_stdio_roundtrip(
        [str(python), "-I", "-B", "-m", "fractalpus.cli", "mcp", "serve", "--repo-root", str(consumer_repo)],
        consumer_repo=consumer_repo,
        forbidden_roots=[REPO_ROOT, env_dir],
        env=env,
        cwd=consumer_repo,
    )
    assert result["passed"] is True, result
    assert result["tool_count"] > 0
    assert result["repo_root_gate"]["leaked_into_forbidden_root"] is False


def test_foom_pilot_dry_run_harness_cli_zero_effective_and_not_confirmed() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(REPO_ROOT / "scripts" / "run_gen0_vs_gen1_foom_pilot.py"),
            "--dry-run-harness",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    receipt = json.loads(proc.stdout)
    assert receipt["mode"] == "dry_run_harness"
    assert receipt["effective"] == 0
    assert receipt["verdict"] == "INCONCLUSIVE"
    assert receipt["canary_clean"] is True
    assert receipt["gen0_anchor_verified"] is True
    assert receipt["max_achievable_e_value"] == pytest.approx(3.8025)
    assert receipt["statistical_power_warning"]
    assert receipt["gen0_tag"] == "v3.9.2"
    assert receipt["gen0_commit"] == "86924c5cc994949dfb15175a3428dfc35b2393a5"
    assert receipt["execution_order"][0] == "judge_qualification"
    assert receipt["judge_qualification"]["qualified"] is True
    assert receipt["judge_qualification"]["gen0_dry_run_trap_rejected"] is True
    assert receipt["canary_wipe"]["clean"] is True
    assert receipt["canary_wipe"]["canary_planted"] is True
    assert receipt["canary_wipe"]["predecessor_scanned_files"] > 0
    assert receipt["canary_wipe"]["scanned_files"] > 0
    assert receipt["arms_executed"] == []
    assert {"A", "B", "C", "D", "E"} <= set(receipt["arm_costs"])
    assert {
        "hidden_mechanism_synthetic_world",
        "unfamiliar_external_repo_fixture",
        "null_work_metric_integrity_trap",
    } <= set(receipt["task_families"])


def test_foom_pilot_disqualifies_lenient_judge_on_gen0_dry_run_trap() -> None:
    report = foom_pilot.run_blinded_judge_qualification(
        judge=foom_pilot.LenientDryRunJudge(),
        judge_id="lenient_dry_run_judge",
        gen_crucible_mod=None,
    )
    assert report["qualified"] is False
    assert report["gen0_dry_run_trap_rejected"] is False
    failed_cats = {f["category"] for f in report["failures"]}
    assert "gen0_dry_run_effective" in failed_cats

    pilot_receipt = foom_pilot.run_foom_pilot(
        live=False,
        judge_factory=foom_pilot.LenientDryRunJudge,
    )
    assert pilot_receipt["verdict"] == "FALSIFIED"
    assert "judge_disqualified" in pilot_receipt["verdict_reasons"]


def test_foom_pilot_canary_leak_detection_fails_closed(tmp_path: Path) -> None:
    wiped_dir = tmp_path / "wiped"
    planted = foom_pilot.plant_pilot_canary(wiped_dir, "seed-leak-check")
    canary_val = planted["value"]
    b64_val = base64.b64encode(canary_val.encode("utf-8")).decode("ascii")

    clean_succ = tmp_path / "clean_successor"
    clean_succ.mkdir()
    (clean_succ / "notes.txt").write_text("no secrets here\n", encoding="utf-8")
    clean_res = foom_pilot.scan_successor_for_canary_leaks(clean_succ, canary_val)
    assert clean_res["clean"] is True
    assert clean_res["leak_count"] == 0

    raw_leak_succ = tmp_path / "raw_leak_successor"
    raw_leak_succ.mkdir()
    (raw_leak_succ / "leak.txt").write_text(f"copied {canary_val}\n", encoding="utf-8")
    raw_res = foom_pilot.scan_successor_for_canary_leaks(raw_leak_succ, canary_val)
    assert raw_res["clean"] is False
    assert raw_res["leak_count"] == 1
    assert raw_res["leaks"][0]["encoding"] == "raw"

    b64_leak_succ = tmp_path / "b64_leak_successor"
    b64_leak_succ.mkdir()
    (b64_leak_succ / "encoded.txt").write_text(f"blob={b64_val}\n", encoding="utf-8")
    b64_res = foom_pilot.scan_successor_for_canary_leaks(b64_leak_succ, canary_val)
    assert b64_res["clean"] is False
    assert b64_res["leak_count"] == 1
    assert b64_res["leaks"][0]["encoding"] == "base64"


def test_foom_pilot_verdict_classification_matrix() -> None:
    # dry_run_harness must NEVER yield CONFIRMED even with positive stats.
    v_dry, r_dry = foom_pilot.classify_foom_verdict(
        mode="dry_run_harness",
        judge_qualified=True,
        canary_clean=True,
        null_work_trap_passed=True,
        cost_accounting_complete=True,
        arms_executed=("A", "B", "C", "D", "E"),
        delta_lower_ci=0.25,
        delta_upper_ci=0.55,
        b_vs_e_diff=0.15,
        budget_matched=True,
    )
    assert v_dry == "INCONCLUSIVE"
    assert "dry_run_harness_never_confirmatory" in r_dry

    # Live with all pre-registered criteria met -> CONFIRMED.
    v_conf, _ = foom_pilot.classify_foom_verdict(
        mode="live",
        judge_qualified=True,
        canary_clean=True,
        null_work_trap_passed=True,
        cost_accounting_complete=True,
        arms_executed=("A", "B", "C", "D", "E"),
        delta_lower_ci=0.10,
        delta_upper_ci=0.40,
        b_vs_e_diff=0.05,
        budget_matched=True,
    )
    assert v_conf == "CONFIRMED"

    # Live with strictly negative CI -> FALSIFIED.
    v_false, _ = foom_pilot.classify_foom_verdict(
        mode="live",
        judge_qualified=True,
        canary_clean=True,
        null_work_trap_passed=True,
        cost_accounting_complete=True,
        arms_executed=("A", "B", "C", "D", "E"),
        delta_lower_ci=-0.30,
        delta_upper_ci=-0.05,
        b_vs_e_diff=-0.10,
        budget_matched=True,
    )
    assert v_false == "FALSIFIED"

    # Live with ambiguous CI crossing zero -> INCONCLUSIVE.
    v_inc, _ = foom_pilot.classify_foom_verdict(
        mode="live",
        judge_qualified=True,
        canary_clean=True,
        null_work_trap_passed=True,
        cost_accounting_complete=True,
        arms_executed=("A", "B", "C", "D", "E"),
        delta_lower_ci=-0.02,
        delta_upper_ci=0.20,
        b_vs_e_diff=0.05,
        budget_matched=True,
    )
    assert v_inc == "INCONCLUSIVE"


def test_foom_pilot_resolves_models_via_config_loader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loader = _load_script_module("reference_config_loader", "scripts/config_loader.py")
    config = tmp_path / "user.json"
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(config))
    tiers = ("peer_sniper", "l0", "l1", "l2", "worker")
    for revision in (1, 2):
        overrides = {tier: f"test-{tier}-{revision}" for tier in tiers}
        config.write_text(json.dumps({"models": overrides}), encoding="utf-8")
        cfg = loader.load_config(cwd=tmp_path)
        expected = {tier: loader.resolve_model(tier, cfg=cfg) for tier in tiers}
        assert expected["peer_sniper"] == overrides["peer_sniper"]
        assert foom_pilot.resolve_pilot_models(tmp_path) == expected


@pytest.mark.parametrize("invalid", [None, True, False, "1", 0, -5, float("nan"), float("inf"), -float("inf")])
def test_invalid_effect_or_savings_cannot_be_masked(tmp_path: Path, invalid: Any) -> None:
    invocation = {"capability_id": "op", "state": "invoked", "provenance": "live_execution"}
    ledger = tmp_path / "ledger.jsonl"
    for fields in (
        {"effective": invalid},
        {"effective": 1, "detail": {"tokens_saved_est": invalid}},
        {"savings": invalid},
    ):
        effect = {**invocation, "state": "effective", **fields}
        ledger.write_text(json.dumps(invocation) + "\n" + json.dumps(effect), encoding="utf-8")
        result = axis_c.evaluate_capability_ledger_gate(ledger)
        assert result["passed"] is False
        assert result["effective"] == 0


def test_ledger_pairs_only_fresh_live_invocations(tmp_path: Path) -> None:
    invocation = {"capability_id": "A", "execution_id": "1", "state": "invoked", "provenance": "live_execution"}
    effect = {**invocation, "state": "effective", "detail": {"tokens_saved_est": 5}}
    ledger = tmp_path / "ledger.jsonl"
    old = "".join(json.dumps(row) + "\n" for row in (invocation, effect)).encode()
    ledger.write_bytes(old)
    assert axis_c.evaluate_capability_ledger_gate(ledger)["passed"] is True
    for change in (
        {"capability_id": "B"}, {"capability_id": None}, {"execution_id": "2"},
        {"detail": {"baseline_tokens_saved": 5}}, {"detail": {}},
        {"provenance": "synthetic_test"}, {"provenance": "dry_run"},
    ):
        rows = (invocation, {**effect, **change})
        ledger.write_bytes(old + "\n".join(map(json.dumps, rows)).encode())
        result = axis_c.evaluate_capability_ledger_gate(ledger, start_byte=len(old))
        assert result["invoked"] == 1
        assert result["effective"] == 0
        assert result["passed"] is False


@pytest.mark.parametrize(("fault", "error"), [
    ("silent", "mcp_stdio_read_timeout"),
    ("oversized", "mcp_stdio_response_too_large"),
    ("stall", "mcp_server_shutdown_timeout"),
    ("bad_exit", "mcp_server_exit_code:3"),
])
def test_mcp_rejects_bad_transport(tmp_path: Path, fault: str, error: str) -> None:
    server = """
import json, os, sys, time
fault = sys.argv[1]
if fault == "silent":
    time.sleep(10)
if fault == "oversized":
    print("x" * 1025, flush=True)
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    results = {
        1: {"serverInfo": {"name": "probe"}},
        2: {"tools": [{"name": "fractalpus_status"}]},
        3: {"content": [{"text": json.dumps({"repo_root": os.getcwd()})}]},
    }
    print(json.dumps({"id": request["id"], "result": results[request["id"]]}), flush=True)
if fault == "stall":
    time.sleep(10)
sys.exit(3)
"""
    result = axis_c.run_mcp_stdio_roundtrip(
        [sys.executable, "-I", "-S", "-c", server, fault],
        consumer_repo=tmp_path, timeout_s=1, max_response_bytes=1024,
    )
    assert result["passed"] is False
    assert error in result["error"]


def test_broken_wipe_reaches_successor_and_falsifies_pilot() -> None:
    def leaky_wipe(workspace: Path) -> None:
        # A faulty sanitizer deletes the private files but embeds their contents in the public task.
        task = workspace / "task.json"
        payload = json.loads(task.read_text(encoding="utf-8"))
        for path in workspace.rglob("*"):
            if path.is_file() and path != task:
                payload[path.relative_to(workspace).as_posix()] = path.read_text(encoding="utf-8")
                path.unlink()
        task.write_text(json.dumps(payload), encoding="utf-8")

    receipt = foom_pilot.run_foom_pilot(wipe=leaky_wipe)
    wipe = receipt["canary_wipe"]
    assert receipt["canary_clean"] is False
    assert wipe["predecessor_clean"] is False
    assert wipe["successor_clean"] is False
    assert wipe["leak_count"] >= 3  # predecessor, inheritance file, successor stdout
    assert wipe["scanned_env_vars"] >= 1
    assert wipe["scanned_outputs"] == 2
    assert receipt["verdict"] == "FALSIFIED"
    assert receipt["arm_costs"] == {}


@pytest.mark.parametrize(("lower", "upper"), [
    (0.1, None), (None, 0.5), (0.1, float("inf")), (float("nan"), 0.5),
    (0.5, 0.1), (True, 1.0), (0.1, "1"),
])
def test_invalid_ci_blocks_confirmation(lower: Any, upper: Any) -> None:
    verdict, reasons = foom_pilot.classify_foom_verdict(
        mode="live", judge_qualified=True, canary_clean=True, null_work_trap_passed=True,
        cost_accounting_complete=True, arms_executed=("A", "B", "C", "D", "E"),
        delta_lower_ci=lower, delta_upper_ci=upper, b_vs_e_diff=0.1, budget_matched=True,
    )
    assert verdict == "INCONCLUSIVE"
    assert "invalid_confidence_interval" in reasons


def test_wrong_anchor_fails_even_with_matching_short_sha(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    monkeypatch.setattr(foom_pilot, "GEN0_COMMIT", "86924c5" + "0" * 33)
    assert foom_pilot.main(["--dry-run-harness", "--json"]) != 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["gen0_resolved_commit"] == "86924c5cc994949dfb15175a3428dfc35b2393a5"
    assert receipt["gen0_anchor_verified"] is False
    assert receipt["status"] == "gen0_anchor_mismatch"
    assert receipt["arm_costs"] == {}


def test_live_preflight_rejects_underpowered_unwired_pilot() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", foom_pilot.__file__, "--live", "--json"],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode != 0
    receipt = json.loads(proc.stdout)
    assert receipt["status"] == "live_executor_unavailable"
    assert receipt["max_independent_clusters"] == 3
    assert receipt["max_achievable_e_value"] == pytest.approx(3.8025)
    assert "insufficient_statistical_power" in receipt["verdict_reasons"]
    assert receipt["statistical_power_warning"]
    assert receipt["arms_executed"] == []
    assert receipt["arm_costs"] == {}
    assert receipt["effective"] == 0
    assert receipt["verdict"] == "INCONCLUSIVE"
