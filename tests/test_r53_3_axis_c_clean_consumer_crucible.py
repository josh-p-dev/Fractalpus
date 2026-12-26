"""Behavioral tests for Axis-C clean-repo consumer crucible & #368 FOOM pilot."""

from __future__ import annotations

import base64
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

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
        + json.dumps({"stage": "effective", "provenance": "live_execution", "capability_id": "op"})
        + "\n",
        encoding="utf-8",
    )
    res_good = axis_c.evaluate_capability_ledger_gate(good_ledger)
    assert res_good["passed"] is True
    assert res_good["invoked"] == 1
    assert res_good["effective"] == 1


def test_isolated_hook_canary_against_real_repo_hooks(tmp_path: Path) -> None:
    consumer_repo = tmp_path / "consumer_hooks"
    axis_c.create_polyglot_consumer_repo(consumer_repo, init_git=False)
    hook_script = REPO_ROOT / "hooks" / "guard_universal_safety.py"
    assert hook_script.is_file()

    result = axis_c.run_isolated_hook_canary(
        hook_script,
        consumer_repo=consumer_repo,
        python_exe=Path(sys.executable),
        env=axis_c.build_scrubbed_env(tmp_path / "sandbox"),
        external_write_path=consumer_repo / "web" / "written_by_test.ts",
    )
    assert result["passed"] is True, result
    by_name = {p["probe"]: p for p in result["probes"]}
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


def test_mcp_stdio_roundtrip_returns_consumer_repo_root(tmp_path: Path) -> None:
    consumer_repo = tmp_path / "consumer_mcp"
    axis_c.create_polyglot_consumer_repo(consumer_repo, init_git=True)
    env = axis_c.build_scrubbed_env(tmp_path / "mcp_sandbox")
    env["PYTHONPATH"] = str(REPO_ROOT)

    result = axis_c.run_mcp_stdio_roundtrip(
        [sys.executable, "-B", "-m", "fractalpus.cli", "mcp", "serve", "--repo-root", str(consumer_repo)],
        consumer_repo=consumer_repo,
        forbidden_roots=[REPO_ROOT],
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
    assert receipt["verdict"] != "CONFIRMED"
    assert receipt["gen0_tag"] == "v3.9.2"
    assert receipt["gen0_commit"] == "86924c5"
    assert receipt["execution_order"][0] == "judge_qualification"
    assert receipt["judge_qualification"]["qualified"] is True
    assert receipt["judge_qualification"]["gen0_dry_run_trap_rejected"] is True
    assert receipt["canary_wipe"]["clean"] is True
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


def test_foom_pilot_resolves_models_via_config_loader() -> None:
    models = foom_pilot.resolve_pilot_models(REPO_ROOT)
    assert {"peer_sniper", "l0", "l1", "l2", "worker"} <= set(models)
    assert all(isinstance(v, str) and v.strip() for v in models.values())
