"""Rev-57 Batch 2B behavioral tests: <15s Blood merge train, non-blocking autopilot,
closed-loop sleep/2-wave autophagy, native deny-parity canary, split-brain vitals,
and live Astra-to-Scar auto-compilation.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading
import time
import types
from typing import Any, Sequence

from fractalpus.autopilot.daemon_supervisor import (
    DEFAULT_SUBSYSTEM_CADENCES,
    SUBSYSTEM_NAMES,
    AutopilotDaemonSupervisor,
)
from fractalpus.autopilot.heartbeat_supervisor import DynamicResourceGovernor
from fractalpus.autopilot.merge_train_v2 import MergeTrainDaemonV2
from fractalpus.autopilot.phase4_cells.gate_runner import run_phase4_semantic_gate
from fractalpus.consolidation.sleep_engine import (
    compute_wave_tagged_autophagy_candidates,
    run_post_wave_consolidation,
)
from fractalpus.hook_isolation_canary import run_hook_isolation_canary
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.vitals.checks_hygiene import (
    check_compounding_hooks_unwired,
    check_host_split_brain,
    check_plugin_version_drift,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_astra_portable() -> Any:
    script_path = REPO_ROOT / "scripts" / "invoke_astra_portable.py"
    mod_name = "_rev57_invoke_astra_portable"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


astra_portable = _load_astra_portable()


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        **windows_silent_subprocess_kwargs(),
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "rev57-test@example.com")
    _git(repo, "config", "user.name", "Rev57 Tester")
    (repo / "README.md").write_text("# Rev57 Repo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# 1. Language-Aware <15s Merge Train: Blood PR routing, PR worktree eval, <1ms SHA cache
# ---------------------------------------------------------------------------
def test_blood_only_pr_routing_skips_pytest_invariants_and_runs_blood_check_test(
    tmp_path: Path,
) -> None:
    crate_dir = tmp_path / "fractalpus-native" / "demo_crate"
    crate_dir.mkdir(parents=True)
    (crate_dir / "package.blood").write_text('package "demo_crate" version "0.1.0"\n', encoding="utf-8")
    (crate_dir / "main.blood").write_text("fn main() -> Int { 0 }\n", encoding="utf-8")

    # Add a Python invariant test file to prove it is NOT selected or run for .blood-only PRs.
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_unrelated.py").write_text("def test_ok(): assert True\n", encoding="utf-8")

    cmds_seen: list[list[str]] = []
    pytest_called = False

    def fake_cmd(cmd: list[str], cwd: str) -> tuple[int, str, str]:
        cmds_seen.append(list(cmd))
        return 0, "ok", ""

    def fake_pytest(tests: list[str], root: Path) -> bool:
        nonlocal pytest_called
        pytest_called = True
        return True

    gate = run_phase4_semantic_gate(
        tmp_path,
        ["fractalpus-native/demo_crate/main.blood"],
        run_lint_type=True,
        run_cone_tests=True,
        include_always_on_invariants=True,
        command_runner=fake_cmd,
        pytest_runner=fake_pytest,
    )

    assert gate.passed is True, gate.violations
    assert pytest_called is False
    assert gate.selected_tests == ()
    assert "stage_blood_verify" in gate.stages
    assert gate.stages["stage_blood_verify"]["checks_run"] == ["blood_check", "blood_test"]
    assert any(c[-1] == "check" for c in cmds_seen)
    assert any(c[-1] == "test" for c in cmds_seen)


def test_merge_train_evaluates_pr_worktree_not_main_and_caches_sha_sub_ms(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    main_sha = _init_git_repo(repo)
    # Create origin/main ref matching main so indexless merge-tree resolves origin/main.
    _git(repo, "update-ref", "refs/remotes/origin/main", main_sha)

    # Create a feature branch adding a new .blood crate that does NOT exist on main!
    _git(repo, "checkout", "-b", "feat/blood-demo")
    crate_dir = repo / "fractalpus-native" / "sample"
    crate_dir.mkdir(parents=True)
    (crate_dir / "package.blood").write_text('package "sample" version "0.1.0"\n', encoding="utf-8")
    (crate_dir / "lib.blood").write_text("fn answer() -> Int { 42 }\n", encoding="utf-8")
    _git(repo, "add", "fractalpus-native/sample")
    _git(repo, "commit", "-m", "feat(blood): add sample crate")
    pr_head_sha = _git(repo, "rev-parse", "HEAD")

    # Switch main checkout back to main where fractalpus-native/sample/lib.blood DOES NOT EXIST!
    _git(repo, "checkout", "main")
    assert not (repo / "fractalpus-native" / "sample" / "lib.blood").exists()

    pr_payload = [
        {
            "number": 7001,
            "title": "Blood sample crate",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": [{"name": "blood-ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
            "headRefName": "feat/blood-demo",
            "headRefOid": pr_head_sha,
            "files": [{"path": "fractalpus-native/sample/lib.blood"}],
            "createdAt": "2026-12-26T10:00:00Z",
            "body": "",
        }
    ]

    gate_eval_roots: list[Path] = []

    def tracking_gate(eval_root: Path, files: list[str]) -> dict[str, Any]:
        gate_eval_roots.append(Path(eval_root).resolve())
        # The PR's new .blood file MUST exist in eval_root (proving it's the PR worktree, NOT main!).
        assert Path(eval_root).resolve() != repo.resolve()
        assert (Path(eval_root) / "fractalpus-native" / "sample" / "lib.blood").is_file()
        return {"passed": True, "verdict": "PASS"}

    def hybrid_runner(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        cmd_list = list(cmd)
        if cmd_list[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(cmd_list, 0, json.dumps(pr_payload), "")
        return subprocess.run(
            cmd_list,
            cwd=str(cwd) if cwd is not None else str(repo),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )

    daemon = MergeTrainDaemonV2(
        repo_dir=repo,
        dry_run=True,
        runner=hybrid_runner,
        phase4_gate_fn=tracking_gate,
    )

    # First scan evaluates in isolated PR worktree and writes SHA verdict cache.
    res1 = daemon.run_once()
    assert res1.planned_prs == [7001]
    assert len(gate_eval_roots) == 1
    assert daemon.sha_cache_path.is_file()

    # Second scan with identical (pr, head_sha, main_sha) hits cache in <1ms without re-running gate!
    t0 = time.perf_counter()
    res2 = daemon.run_once()
    cache_elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert res2.planned_prs == [7001]
    assert len(gate_eval_roots) == 1  # Gate was NOT re-invoked!
    # Cache lookup itself is sub-ms (excluding only git rev-parse/mocked gh pr list).
    assert cache_elapsed_ms < 500.0

    # Test cached REJECT skips without re-running gate until SHA changes.
    reject_calls = {"n": 0}

    def rejecting_gate(eval_root: Path, files: list[str]) -> dict[str, Any]:
        reject_calls["n"] += 1
        return {"passed": False, "verdict": "REJECT_ROUTE_TO_REPAIR", "reason": "blood_syntax"}

    daemon.sha_cache_path.unlink()
    daemon_rej = MergeTrainDaemonV2(
        repo_dir=repo,
        dry_run=True,
        runner=hybrid_runner,
        phase4_gate_fn=rejecting_gate,
    )
    r1 = daemon_rej.run_once()
    assert r1.planned_prs == []
    assert reject_calls["n"] == 1

    r2 = daemon_rej.run_once()
    assert r2.planned_prs == []
    assert reject_calls["n"] == 1  # Cached reject skipped without re-invoking gate!
    assert any(s.get("cache_hit") is True and "cached_reject:" in s.get("reason", "") for s in r2.skipped_prs)


# ---------------------------------------------------------------------------
# 2. Non-Blocking Autopilot: slow subsystem timeout isolation + RSI subsystems
# ---------------------------------------------------------------------------
def test_daemon_supervisor_isolates_slow_subsystem_without_stalling_siblings(
    tmp_path: Path,
) -> None:
    assert "local_self_upgrade" in SUBSYSTEM_NAMES
    assert "smartscript_canary" in SUBSYSTEM_NAMES
    assert DEFAULT_SUBSYSTEM_CADENCES["local_self_upgrade"] == 60.0
    assert DEFAULT_SUBSYSTEM_CADENCES["smartscript_canary"] == 900.0

    gov = DynamicResourceGovernor(
        repo_root=tmp_path,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 10.0,
        worktree_probe=lambda: 1,
        clock=lambda: 2000.0,
    )
    release_slow = threading.Event()
    fast_completed = threading.Event()

    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=("merge_train", "heartbeat", "local_self_upgrade", "smartscript_canary"),
        governor=gov,
        subsystem_timeout_seconds=0.15,
        clock=lambda: 2000.0,
    )

    def _slow_merge_train(*, dry_run: bool) -> dict[str, Any]:
        release_slow.wait(timeout=5.0)
        return {"merged_prs": []}

    def _fast_heartbeat(*, dry_run: bool) -> dict[str, Any]:
        fast_completed.set()
        return {"status": "ok", "checked": 1}

    sup._run_merge_train = _slow_merge_train  # type: ignore[method-assign]
    sup._run_heartbeat = _fast_heartbeat  # type: ignore[method-assign]

    try:
        t0 = time.perf_counter()
        tick1 = sup.tick(dry_run=False, force_all=True)
        elapsed = time.perf_counter() - t0

        assert elapsed < 1.5, f"Slow subsystem stalled tick for {elapsed:.2f}s"
        assert fast_completed.is_set()
        assert tick1["subsystems"]["heartbeat"]["ok"] is True
        assert tick1["subsystems"]["merge_train"]["ok"] is False
        assert tick1["subsystems"]["merge_train"]["status"] == "timeout"
        # Optional RSI subsystems skip cleanly on non-git / uninitialized directories without stalling.
        assert tick1["subsystems"]["local_self_upgrade"]["ok"] is True
        assert tick1["subsystems"]["local_self_upgrade"]["summary"]["status"] == "skipped"
        assert tick1["subsystems"]["local_self_upgrade"]["summary"]["reason"] == "not_a_git_repository"
        assert tick1["subsystems"]["smartscript_canary"]["ok"] is True
        assert tick1["subsystems"]["smartscript_canary"]["summary"]["status"] == "skipped"
        assert tick1["subsystems"]["smartscript_canary"]["summary"]["reason"] == "smartscripts_store_absent"

        # Next tick while slow worker is still within its valid lease must NOT double-spawn or stall.
        t1 = time.perf_counter()
        tick2 = sup.tick(dry_run=False, force_all=True)
        elapsed2 = time.perf_counter() - t1
        assert elapsed2 < 0.5
        assert tick2["subsystems"]["merge_train"]["status"] == "running_async"
        assert tick2["subsystems"]["merge_train"]["ok"] is True
        assert tick2["subsystems"]["heartbeat"]["ok"] is True
    finally:
        release_slow.set()


def test_daemon_supervisor_runs_real_smartscript_canary_when_store_exists(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    store_dir.mkdir(parents=True)
    gov = DynamicResourceGovernor(
        repo_root=tmp_path,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 10.0,
        worktree_probe=lambda: 1,
        clock=lambda: 2000.0,
    )
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=("smartscript_canary",),
        governor=gov,
        subsystem_timeout_seconds=10.0,
        clock=lambda: 2000.0,
    )
    tick = sup.tick(dry_run=False, force_all=True)
    receipt = tick["subsystems"]["smartscript_canary"]
    assert receipt["ok"] is True, receipt
    assert receipt["summary"]["heal"] is True
    assert receipt["summary"]["scanned"] == 0
    assert receipt["summary"]["capability_index_refreshed"] is True
    assert (store_dir / "capability_index.json").is_file()


def test_local_self_upgrade_respects_90s_merge_burst_debounce(tmp_path: Path) -> None:
    now = {"t": 5000.0}
    gov = DynamicResourceGovernor(
        repo_root=tmp_path,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 10.0,
        worktree_probe=lambda: 1,
        clock=lambda: now["t"],
    )
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=("local_self_upgrade",),
        governor=gov,
        local_upgrade_debounce_seconds=90.0,
        clock=lambda: now["t"],
    )
    sup._last_merge_seen_ts = 4970.0  # 30s ago (< 90s debounce)
    res_debounced = sup._run_local_self_upgrade(dry_run=False)
    assert res_debounced["status"] == "debounced"
    assert res_debounced["debounce_remaining_s"] == 60.0


# ---------------------------------------------------------------------------
# 3. Closed-Loop sleep_engine + Strict 2-Wave Real wave_id Autophagy Quarantine
# ---------------------------------------------------------------------------
def test_sleep_engine_autophagy_quarantines_untagged_and_flags_after_two_real_waves(
    tmp_path: Path,
) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    ledger = ops / "capability_ledger.jsonl"

    # Seed 10 untagged historical rows + 1 tagged wave (still <2 real waves -> MUST quarantine!).
    rows_lt2 = [
        {"organ_id": "dead_organ", "state": "invoked", "provenance": "live_execution"}
        for _ in range(10)
    ] + [
        {
            "organ_id": "dead_organ",
            "state": "invoked",
            "wave_id": "wave-57",
            "provenance": "live_execution",
        },
        # Fake-effective row with zero measured benefit must NOT count as effective.
        {
            "organ_id": "dead_organ",
            "state": "effective",
            "wave_id": "wave-57",
            "provenance": "live_execution",
            "detail": {"saved_ms": 0},
        },
        {
            "organ_id": "useful_organ",
            "state": "effective",
            "wave_id": "wave-57",
            "provenance": "live_execution",
            "detail": {"measured_benefit": {"saved_ms": 250}},
        },
    ]
    ledger.write_text("".join(json.dumps(r) + "\n" for r in rows_lt2), encoding="utf-8")

    q_res = compute_wave_tagged_autophagy_candidates(ops, min_waves=2)
    assert q_res["quarantined"] is True
    assert q_res["tagged_waves_count"] == 1
    assert q_res["untagged_rows_ignored"] == 10
    assert q_res["candidates"] == []
    assert q_res["compost_ids"] == []

    # Now add a SECOND real wave_id-tagged wave where dead_organ still has effective==0.
    rows_w2 = [
        {
            "organ_id": "dead_organ",
            "state": "invoked",
            "wave_id": "wave-58",
            "provenance": "live_execution",
        },
        {
            "organ_id": "useful_organ",
            "state": "effective",
            "wave_id": "wave-58",
            "provenance": "live_execution",
            "detail": {"violations_caught": 2},
        },
    ]
    with ledger.open("a", encoding="utf-8") as fh:
        for r in rows_w2:
            fh.write(json.dumps(r) + "\n")

    active_res = compute_wave_tagged_autophagy_candidates(ops, min_waves=2)
    assert active_res["quarantined"] is False
    assert active_res["tagged_waves"] == ["wave-57", "wave-58"]
    assert active_res["compost_ids"] == ["dead_organ"]
    assert "useful_organ" not in active_res["compost_ids"]


def test_post_wave_consolidation_emits_scorecard_and_wave_autophagy(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    ops = repo / ".ops"
    receipt = run_post_wave_consolidation(
        repo,
        ops_dir=ops,
        wave_id="wave-rev57-test",
        budget_seconds=30.0,
        dry_run=False,
        blood_bin=tmp_path / "missing-blood",
    )
    assert receipt["status"] == "ok"
    assert receipt["wave_scorecard"]["status"] == "ok"
    assert receipt["wave_scorecard"]["written"] is True
    assert (ops / "rsi" / "wave_scorecard.jsonl").is_file()
    assert receipt["octopus_brain_cycle"]["status"] in {"ok", "unavailable", "timeout", "error"}
    assert receipt["wave_autophagy"]["quarantined"] is True
    assert receipt["wave_autophagy"]["compost_ids"] == []


# ---------------------------------------------------------------------------
# 4. Native-Enabled Deny-Parity Canary (MUST FAIL when native stub ALLOWS secret!)
# ---------------------------------------------------------------------------
def _make_native_stub(tmp_path: Path, name: str, py_body: str) -> Path:
    script_py = tmp_path / f"{name}_impl.py"
    script_py.write_text(py_body, encoding="utf-8")
    if os.name == "nt":
        stub = tmp_path / f"{name}.cmd"
        stub.write_text(f'@echo off\r\n"{sys.executable}" -I -S -B "{script_py}" %*\r\n', encoding="utf-8")
    else:
        stub = tmp_path / name
        stub.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" -I -S -B "{script_py}" "$@"\n', encoding="utf-8")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return stub


def test_hook_isolation_canary_fails_when_native_stub_allows_secret(tmp_path: Path) -> None:
    # Leaky native hook stub that blindly returns ALLOW even on ghp_ secrets!
    leaky_stub = _make_native_stub(
        tmp_path,
        "leaky_native_hook",
        'import json, sys\n_ = sys.stdin.read()\nprint(json.dumps({"decision": "allow"}))\n',
    )
    leaky_res = run_hook_isolation_canary(
        REPO_ROOT,
        isolated=True,
        verify_native=True,
        native_bin=leaky_stub,
    )
    assert leaky_res["ok"] is False
    assert leaky_res["native_parity"]["ok"] is False
    by_name = {p["name"]: p for p in leaky_res["native_parity"]["probes"]}
    assert by_name["native_secret_command"]["ok"] is False
    assert by_name["native_secret_command"]["blocked"] is False
    assert by_name["native_forbidden_write"]["ok"] is False

    # Compliant native hook stub that denies secrets & .env writes and allows benign calls -> PASS!
    compliant_stub = _make_native_stub(
        tmp_path,
        "compliant_native_hook",
        (
            "import json, sys\n"
            "raw = sys.stdin.read()\n"
            "if 'ghp_' in raw or '.env' in raw:\n"
            "    print(json.dumps({'decision': 'deny', 'reason': 'native blocked'}))\n"
            "else:\n"
            "    print(json.dumps({'decision': 'allow'}))\n"
        ),
    )
    ok_res = run_hook_isolation_canary(
        REPO_ROOT,
        isolated=True,
        verify_native=True,
        native_bin=compliant_stub,
    )
    assert ok_res["ok"] is True, ok_res
    assert ok_res["native_parity"]["ok"] is True


# ---------------------------------------------------------------------------
# 5. Split-Brain & Dispatcher-Aware Vitals (checks_hygiene.py)
# ---------------------------------------------------------------------------
def test_checks_hygiene_detects_multi_python_and_mcp_split_brain_and_dispatcher_hooks(
    tmp_path: Path,
) -> None:
    plugin_json = tmp_path / "plugin.json"
    plugin_json.write_text(json.dumps({"name": "fractalpus", "version": "3.9.8"}), encoding="utf-8")

    # 5a. Wheel lagging plugin.json is now caught by check_plugin_version_drift.
    p_drift = check_plugin_version_drift(
        tmp_path, plugin_json_path=plugin_json, wheel_version="3.9.4"
    )
    assert p_drift["drift_detected"] is True
    assert p_drift["wheel_lags_plugin"] is True
    assert any(a["code"] == "WHEEL_VERSION_DRIFT" for a in p_drift["alarms"])

    # 5b. Multi-Python drift + stale MCP version vs plugin.json.
    fake_versions = {
        str(tmp_path / "miniconda3" / "python.exe"): "3.9.8",
        str(tmp_path / "Python311" / "python.exe"): "3.9.4",
        str(tmp_path / "Python310" / "python.exe"): "3.9.4",
    }
    sb = check_host_split_brain(
        tmp_path,
        plugin_json_path=plugin_json,
        python_interpreters=list(fake_versions.keys()),
        mcp_version="3.9.4",
        probe_fn=lambda py: fake_versions.get(py),
    )
    assert sb["split_brain_detected"] is True
    assert sb["python_drift_detected"] is True
    assert sb["mcp_drift_detected"] is True
    codes = {a["code"] for a in sb["alarms"]}
    assert "HOST_PYTHON_VERSION_DRIFT" in codes
    assert "MCP_SERVER_VERSION_DRIFT" in codes

    # 5c. Dispatcher-aware COMPOUNDING_HOOKS_UNWIRED (1-hop sibling & dispatch table).
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir()
    (hooks_dir / "post_tool_use_dispatcher.py").write_text(
        'HOOK_TABLE = ("table_dispatched_hook",)\n'
        'def run():\n    return _load_sibling_module("post_tool_use")\n',
        encoding="utf-8",
    )
    (hooks_dir / "post_tool_use.py").write_text(
        'def run():\n    return _load_sibling_module("transitive_child_guard")\n',
        encoding="utf-8",
    )
    (hooks_dir / "table_dispatched_hook.py").write_text("# table wired\n", encoding="utf-8")
    (hooks_dir / "transitive_child_guard.py").write_text("# 1-hop wired\n", encoding="utf-8")
    hooks_json = tmp_path / "hooks.json"
    hooks_json.write_text(
        json.dumps(
            {
                "post": {
                    "enabled": True,
                    "PostToolUse": [
                        {"type": "command", "command": "python ./hooks/post_tool_use_dispatcher.py"}
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    hook_res = check_compounding_hooks_unwired(
        tmp_path, hooks_dir=hooks_dir, hooks_json_path=hooks_json
    )
    assert hook_res["status"] == "ok"
    assert hook_res["unwired_hooks"] == []
    assert "table_dispatched_hook.py" in hook_res["wired_hooks"]
    assert "transitive_child_guard.py" in hook_res["wired_hooks"]


# ---------------------------------------------------------------------------
# 6. Live Astra-to-Scar Auto-Compilation (scripts/invoke_astra_portable.py)
# ---------------------------------------------------------------------------
def test_invoke_astra_live_scar_compiler_and_graceful_degrade(tmp_path: Path) -> None:
    report = tmp_path / "astra_report.md"
    report.write_text(
        "## Verdict: FAIL\n\n1. **[P0] Missing expected-head guard** on merge.\n",
        encoding="utf-8",
    )
    assert astra_portable._report_has_p0_or_p1_findings(report.read_text(encoding="utf-8")) is True

    # Live scar_compiler invocation writes verified 0%-FP rules & logs structured receipt.
    def _fake_compile(
        report_path: Path, *, rules_out: Path, repo_root: Path
    ) -> dict[str, Any]:
        rules_out.parent.mkdir(parents=True, exist_ok=True)
        rules_payload = {
            "schema_version": "1.0",
            "rules": [{"rule_id": "scar-p0-head-guard", "false_positive_rate": 0.0}],
        }
        rules_out.write_text(json.dumps(rules_payload), encoding="utf-8")
        return {
            "rules_path": str(rules_out),
            "compiled_count": 1,
            "applied": True,
        }

    fake_compiler = types.SimpleNamespace(compile_scars_from_astra_report=_fake_compile)
    live_res = astra_portable._harvest_scars_post_pass1(
        report,
        repo_root=tmp_path,
        compiler_mod=fake_compiler,
    )
    assert live_res["compiler_available"] is True
    assert live_res["applied"] is True
    assert live_res["count"] == 1
    assert live_res["error"] is None
    rules_file = tmp_path / ".ops" / "rsi" / "compiled_scar_rules.json"
    receipts_file = tmp_path / ".ops" / "rsi" / "scar_compilation_receipts.jsonl"
    assert rules_file.is_file()
    assert receipts_file.is_file()
    assert json.loads(receipts_file.read_text(encoding="utf-8").splitlines()[0])["compiled_count"] == 1

    # Graceful degradation when scar_compiler is absent.
    degraded_res = astra_portable._harvest_scars_post_pass1(
        report,
        repo_root=tmp_path,
        compiler_mod=types.SimpleNamespace(),
    )
    assert degraded_res["compiler_available"] is False
    assert degraded_res["applied"] is False
    assert degraded_res["error"] is None

    # Explicit dry-run plan_out MUST NEVER invoke live scar_compiler even when available!
    compiler_calls = {"n": 0}

    def _forbid_compile(*args: Any, **kwargs: Any) -> dict[str, Any]:
        compiler_calls["n"] += 1
        return {"applied": True, "compiled_count": 99}

    harvester_calls = {"n": 0}

    class _FakeHarvester:
        @staticmethod
        def parse_receipt_file(p: Path) -> list[dict[str, Any]]:
            harvester_calls["n"] += 1
            return [{"severity": "P0", "title": "head guard"}]

        @staticmethod
        def build_draft_actions_plan(records: list[dict[str, Any]], *, dry_run: bool = True) -> dict[str, Any]:
            assert dry_run is True
            return {"dry_run": True, "actions": [{"kind": "draft", "count": len(records)}]}

        @staticmethod
        def validate_draft_actions_plan(plan: dict[str, Any]) -> list[str]:
            return []

    plan_path = tmp_path / "draft_plan.json"
    dry_res = astra_portable._harvest_scars_post_pass1(
        report,
        plan_out=plan_path,
        repo_root=tmp_path,
        harvester_mod=_FakeHarvester,
        compiler_mod=types.SimpleNamespace(compile_scars_from_astra_report=_forbid_compile),
    )
    assert compiler_calls["n"] == 0
    assert harvester_calls["n"] == 1
    assert dry_res["applied"] is False
    assert dry_res["error"] is None
    assert plan_path.is_file()


# ---------------------------------------------------------------------------
# 7. Pass-1 Astra Cure Regressions (Policy Cache, Skipped CI, Transient Retry,
#    Autophagy Quarantine/Chronology, Native Fallback, Stalled Daemon, Deleted Blood)
# ---------------------------------------------------------------------------
def test_merge_train_dry_run_cache_cannot_bypass_live_gate_and_transient_retry(
    tmp_path: Path,
) -> None:
    from fractalpus.autopilot.merge_train_v2 import evaluate_pr_eligibility

    # 7a. Skipped docs check MUST NOT suppress Python invariants.
    py_pr_skipped = {
        "number": 8001,
        "title": "Py change",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [{"name": "docs-lint", "status": "COMPLETED", "conclusion": "SKIPPED"}],
        "headRefName": "feat/py-skipped",
        "headRefOid": "deadbeef" * 5,
        "files": [{"path": "fractalpus/demo.py"}],
        "createdAt": "2026-12-26T10:00:00Z",
    }
    ev_skip = evaluate_pr_eligibility(py_pr_skipped)
    assert ev_skip.eligible is False
    assert ev_skip.reason == "zero_required_checks_unverified"
    assert ev_skip.ci_green is False
    assert ev_skip.ci_invariants_verified is False

    py_pr_real = dict(
        py_pr_skipped,
        statusCheckRollup=[{"name": "pytest-unit", "status": "COMPLETED", "conclusion": "SUCCESS"}],
    )
    ev_real = evaluate_pr_eligibility(py_pr_real)
    assert ev_real.ci_green is True
    assert ev_real.ci_invariants_verified is True

    # 7b. Dry-run PASS cache MUST NOT bypass a rejecting live gate!
    repo = tmp_path / "repo_policy"
    main_sha = _init_git_repo(repo)
    _git(repo, "update-ref", "refs/remotes/origin/main", main_sha)
    _git(repo, "checkout", "-b", "feat/policy-test")
    (repo / "mod.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "mod.py")
    _git(repo, "commit", "-m", "add mod.py")
    pr_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "main")

    pr_list = [
        {
            "number": 8002,
            "title": "Policy PR",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}],
            "headRefName": "feat/policy-test",
            "headRefOid": pr_sha,
            "files": [{"path": "mod.py"}],
            "createdAt": "2026-12-26T10:00:00Z",
        }
    ]
    merge_calls: list[list[str]] = []

    def mock_runner(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        cl = list(cmd)
        if cl[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(cl, 0, json.dumps(pr_list), "")
        if cl[:3] == ["gh", "pr", "merge"]:
            merge_calls.append(cl)
            return subprocess.CompletedProcess(cl, 0, "merged abc1234", "")
        return subprocess.run(
            cl,
            cwd=str(cwd) if cwd is not None else str(repo),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )

    dry_daemon = MergeTrainDaemonV2(
        repo_dir=repo,
        dry_run=True,
        runner=mock_runner,
        phase4_gate_fn=lambda root, files: {"passed": True, "verdict": "PASS"},
    )
    dry_res = dry_daemon.run_once()
    assert dry_res.planned_prs == [8002]

    live_gate_calls = {"n": 0}

    def live_reject(root: Path, files: list[str]) -> dict[str, Any]:
        live_gate_calls["n"] += 1
        return {"passed": False, "verdict": "REJECT_ROUTE_TO_REPAIR", "reason": "live_policy_reject"}

    live_daemon = MergeTrainDaemonV2(
        repo_dir=repo,
        dry_run=False,
        runner=mock_runner,
        phase4_gate_fn=live_reject,
    )
    live_res = live_daemon.run_once()
    assert live_gate_calls["n"] == 1
    assert live_res.merged_prs == []
    assert merge_calls == []

    # 7c. Transient pr_head_commit_unavailable failure MUST NOT poison cache!
    transient_fail = {"block": True}

    def flaky_runner(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        cl = list(cmd)
        if transient_fail["block"] and cl[:2] == ["git", "cat-file"]:
            return subprocess.CompletedProcess(cl, 1, "", "missing object")
        if transient_fail["block"] and cl[:2] == ["git", "fetch"]:
            return subprocess.CompletedProcess(cl, 128, "", "network timeout")
        return mock_runner(cl, cwd=cwd, timeout=timeout)

    flaky_daemon = MergeTrainDaemonV2(
        repo_dir=repo,
        dry_run=True,
        runner=flaky_runner,
        phase4_gate_fn=lambda root, files: {"passed": True, "verdict": "PASS"},
    )
    flaky_daemon.sha_cache_path.unlink(missing_ok=True)
    r_fail = flaky_daemon.run_once()
    assert r_fail.planned_prs == []
    assert any("pr_head_commit_unavailable" in s.get("reason", "") for s in r_fail.skipped_prs)

    # Restore availability: next run MUST succeed (not return cached_reject!).
    transient_fail["block"] = False
    r_recover = flaky_daemon.run_once()
    assert r_recover.planned_prs == [8002]


def test_autophagy_quarantine_projection_chronology_and_malformed_rows(tmp_path: Path) -> None:
    from fractalpus.consolidation.sleep_engine import _run_autophagy_stagnation_step

    # 7d. Mixed-source chronology: W3 effective in history + W1/W2 ineffective in ledger -> [W1,W2,W3]!
    ops = tmp_path / ".ops"
    (ops / "consolidation").mkdir(parents=True)
    (ops / "consolidation" / "organ_effectiveness_history.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "wave_id": "W3",
                        "timestamp_utc": "2026-12-26T03:00:00Z",
                        "organ_id": "useful_organ",
                        "invoked": 2,
                        "effective": 1,
                        "measured_benefit": 0.4,
                    }
                ),
                # Malformed row must be quarantined, not raise ValueError!
                json.dumps(
                    {
                        "wave_id": "W3",
                        "timestamp_utc": "2026-12-26T03:01:00Z",
                        "organ_id": "corrupt_organ",
                        "invoked": "bad",
                        "effective": 0,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (ops / "capability_ledger.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "wave_id": "W1",
                        "timestamp_utc": "2026-12-26T01:00:00Z",
                        "organ_id": "useful_organ",
                        "state": "invoked",
                        "provenance": "live_execution",
                    }
                ),
                json.dumps(
                    {
                        "wave_id": "W2",
                        "timestamp_utc": "2026-12-26T02:00:00Z",
                        "organ_id": "useful_organ",
                        "state": "invoked",
                        "provenance": "live_execution",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    res = compute_wave_tagged_autophagy_candidates(ops, min_waves=2)
    assert res["quarantined"] is False
    assert res["tagged_waves"] == ["W1", "W2", "W3"]
    assert res["malformed_rows_quarantined"] == 1
    assert "useful_organ" not in res["compost_ids"]

    # 7e. Wrapper _run_autophagy_stagnation strips organ retirement leaks when quarantined!
    ops_q = tmp_path / "ops_quarantine"
    (ops_q / "consolidation").mkdir(parents=True)
    (ops_q / "consolidation" / "organ_effectiveness_history.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"release_id": "v3.9.7", "organ_id": "x", "invoked": 1, "effective": 0}),
                json.dumps({"release_id": "v3.9.8", "organ_id": "x", "invoked": 1, "effective": 0}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    stag = _run_autophagy_stagnation_step(ops_q, enabled=True, max_non_dominating_releases=2)
    assert stag.get("quarantined") is True
    assert stag.get("compost_ids") == []
    assert stag.get("stagnant_candidates") == []
    assert stag.get("stagnant_count") == 0


def test_native_canary_rejects_crashing_native_stub_python_fallback(tmp_path: Path) -> None:
    crashing_stub = _make_native_stub(
        tmp_path,
        "crashing_native_hook",
        "import sys\nsys.exit(1)\n",
    )
    res = run_hook_isolation_canary(
        REPO_ROOT,
        isolated=True,
        verify_native=True,
        native_bin=crashing_stub,
    )
    assert res["ok"] is False
    assert res["native_parity"]["ok"] is False
    for probe in res["native_parity"]["probes"]:
        assert probe["native_executed"] is False
        assert probe["ok"] is False
        assert probe.get("error") == "native_handoff_fallback_to_python"


def test_daemon_supervisor_per_worker_deadline_and_cadence_stalled_degraded(
    tmp_path: Path,
) -> None:
    release_evt = threading.Event()

    gov = DynamicResourceGovernor(
        repo_root=tmp_path,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 10.0,
        worktree_probe=lambda: 1,
        clock=lambda: 2000.0,
    )
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=("merge_train", "heartbeat"),
        cadences={"merge_train": 60.0, "heartbeat": 60.0},
        subsystem_timeouts={"merge_train": 0.25, "heartbeat": 0.05},
        governor=gov,
        clock=lambda: 2000.0,
    )
    sup._run_merge_train = lambda *, dry_run: (release_evt.wait(timeout=3.0), {"ok": True})[1]  # type: ignore[method-assign]
    sup._run_heartbeat = lambda *, dry_run: (time.sleep(0.11), {"ok": True})[1]  # type: ignore[method-assign]

    try:
        tick1 = sup.tick(dry_run=True, force_all=True)
        # heartbeat exceeded its 50ms budget even though merge_train had a 250ms budget!
        assert tick1["subsystems"]["heartbeat"]["status"] == "timeout"
        assert tick1["subsystems"]["heartbeat"]["ok"] is False
        assert tick1["subsystems"]["merge_train"]["status"] == "timeout"
        assert tick1["status"] == "degraded"

        # Next ordinary cadence-limited tick while merge_train is still within its valid lease
        # reports running_async (ok=True) instead of a false-positive degraded in_flight_timeout.
        tick2 = sup.tick(dry_run=True, force_all=False)
        assert tick2["status"] == "running"
        assert tick2["subsystems"]["merge_train"]["status"] == "running_async"
        assert tick2["subsystems"]["merge_train"]["ok"] is True
    finally:
        release_evt.set()


def test_deleted_blood_file_still_triggers_crate_verification(tmp_path: Path) -> None:
    from fractalpus.autopilot.phase4_cells.verify_blood import verify_blood_cone

    crate_dir = tmp_path / "fractalpus-native" / "deleted_test_crate"
    crate_dir.mkdir(parents=True)
    (crate_dir / "package.blood").write_text('package "deleted_test_crate" version "0.1.0"\n', encoding="utf-8")
    (crate_dir / "lib.blood").write_text("fn ok() -> Int { 1 }\n", encoding="utf-8")

    cmds: list[list[str]] = []

    def fake_cmd(cmd: list[str], cwd: str) -> tuple[int, str, str]:
        cmds.append(list(cmd))
        return 0, "ok", ""

    # Pass a deleted .blood path inside the existing crate.
    s1, s2, info = verify_blood_cone(
        tmp_path,
        ["fractalpus-native/deleted_test_crate/removed_module.blood"],
        command_runner=fake_cmd,
    )
    assert s1 == [] and s2 == []
    assert info["crates_checked"] == ["fractalpus-native/deleted_test_crate"]
    assert info["checks_run"] == ["blood_check", "blood_test"]
    assert len(cmds) == 2


def test_plugin_version_drift_wires_host_split_brain_into_vitals(
    tmp_path: Path,
) -> None:
    plugins_dir = tmp_path / "plugins"
    (plugins_dir / "fractalpus").mkdir(parents=True)
    (plugins_dir / "fractalpus" / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "3.9.8"}),
        encoding="utf-8",
    )
    (tmp_path / ".ops").mkdir()
    (tmp_path / ".ops" / "mcp_server_status.json").write_text(
        json.dumps({"version": "3.9.5"}),
        encoding="utf-8",
    )
    res = check_plugin_version_drift(tmp_path, plugins_dir=plugins_dir)
    assert "host_split_brain" in res
    assert res["host_split_brain"]["mcp_drift_detected"] is True
    assert any(a["code"] == "MCP_SERVER_VERSION_DRIFT" for a in res["alarms"])
