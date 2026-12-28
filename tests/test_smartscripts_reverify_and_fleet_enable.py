"""Behavioral tests for legacy SmartScript reverify normalization and fleet auto-enable."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from fractalpus.doctor import _check_smartscripts_integrity
from fractalpus.smartscripts import fleet_ops
from fractalpus.smartscripts.canary import SmartScriptCanary, run_smartscript_canary
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    _sha256_hex,
    generate_script_source,
)
from fractalpus.smartscripts.healer import _step_index_or_default
from fractalpus.smartscripts.runtime import SmartScriptStore, retire_skill


def _write_legacy_day0_skill(store_dir: Path, skill_id: str, commands: list[str]) -> Path:
    sdir = store_dir / skill_id
    sdir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "cost_tier": "$0",
        "degraded": False,
        "description": f"Legacy day0 skill {skill_id}",
        "enabled": True,
        "schema_version": "1.0",
        "seeded_by": "day0_awakening",
        "skill_id": skill_id,
        "stack": "universal",
        "status": "enabled",
        "steps": [{"command": cmd, "kind": "shell"} for cmd in commands],
        "tags": ["universal", "day0"],
        "version": 1,
        "workflow_name": skill_id,
    }
    manifest_path = sdir / "v1.manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (sdir / "active.json").write_text(
        json.dumps({"skill_id": skill_id, "active_version": 1, "enabled": True, "degraded": False})
        + "\n",
        encoding="utf-8",
    )
    return manifest_path


def _init_minimal_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    return root


def _write_signed_skill(
    store_dir: Path,
    skill_id: str,
    steps: list[SmartScriptStep],
    *,
    enabled: bool = True,
    degraded: bool = False,
    rollback_disabled: bool = False,
    rollback_reason: str = "",
) -> Path:
    sdir = store_dir / skill_id
    sdir.mkdir(parents=True, exist_ok=True)
    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=f"Workflow {skill_id}",
        version=1,
        schema_version="2.1",
        manifest_schema_version="2.1",
        steps=steps,
        compiled_at_utc="2026-12-26T00:00:00Z",
        script_filename="v1_script.py",
        enabled=enabled,
        degraded=degraded,
        rollback_disabled=rollback_disabled,
        rollback_reason=rollback_reason,
    )
    src = generate_script_source(manifest)
    manifest.script_sha256 = _sha256_hex(src)
    manifest.manifest_sha256 = manifest.compute_sha256()
    (sdir / "v1_script.py").write_text(src, encoding="utf-8")
    manifest.save(sdir / "v1.manifest.json")
    (sdir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
                "active_version": 1,
                "health_state": "degraded" if degraded else "healthy",
                "degraded": degraded,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return sdir


def test_legacy_day0_manifest_loads_without_step_index_and_preserves_disk_file(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    manifest_path = _write_legacy_day0_skill(
        store_dir,
        "pulse",
        ["git status --short", "git branch --show-current"],
    )
    original_bytes = manifest_path.read_bytes()

    store = SmartScriptStore(store_dir, include_builtin=False)
    listed = store.list_skills()
    assert len(listed) == 1
    assert "error" not in listed[0]
    assert listed[0]["active_version"] == 1
    assert listed[0]["step_count"] == 2
    assert listed[0]["enabled"] is True

    manifest, loaded_path, script_path = store.load_manifest("pulse")
    assert loaded_path == manifest_path
    assert [step.step_index for step in manifest.steps] == [0, 1]
    assert manifest.steps[0].step_kind == "shell"
    assert manifest.steps[0].params == {"argv": ["git", "status", "--short"]}
    assert manifest.steps[1].params == {"argv": ["git", "branch", "--show-current"]}

    # Normalization must not alter disk contents or fabricate signatures.
    assert manifest_path.read_bytes() == original_bytes
    ok, msg = manifest.verify_integrity(script_path)
    assert ok is False
    assert "manifest_sha256 is empty" in msg


def test_signed_manifest_missing_step_index_loads_cleanly_but_fails_integrity(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="git",
        params={"argv": ["git", "status", "--short"]},
    )
    sdir = _write_signed_skill(store_dir, "signed-stripped", [step])
    mpath = sdir / "v1.manifest.json"
    raw = json.loads(mpath.read_text(encoding="utf-8"))
    raw["steps"][0].pop("step_index")
    mpath.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")

    store = SmartScriptStore(store_dir, include_builtin=False)
    manifest, _, script_path = store.load_manifest("signed-stripped")
    assert manifest.steps[0].step_index == 0

    ok, msg = manifest.verify_integrity(script_path)
    assert ok is False
    assert "manifest_sha256 mismatch" in msg


def test_reverify_all_handles_mixed_legacy_and_signed_manifests_without_keyerror(
    tmp_path: Path,
) -> None:
    repo = _init_minimal_repo(tmp_path / "repo")
    store_dir = repo / ".ops" / "smartscripts"
    fleet_ops.materialize_fleet_skill("ci-unblock", store_dir)
    _write_legacy_day0_skill(store_dir, "py-lint", ["ruff check ."])

    worktree_root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(worktree_root)}
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.smartscripts",
            "reverify",
            "--all",
            "--store-dir",
            str(store_dir),
            "--json",
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    payload = json.loads(proc.stdout)
    assert "step_index" not in str(payload.get("error", ""))
    by_id = {row["skill_id"]: row for row in payload["results"]}
    assert by_id["ci-unblock"]["integrity_ok"] is True
    assert by_id["ci-unblock"]["message"] == "ok"
    assert by_id["py-lint"]["integrity_ok"] is False
    assert "manifest_sha256 is empty" in by_id["py-lint"]["message"]


def test_canary_heal_clears_v1_degraded_flag_and_restores_doctor_ok(
    tmp_path: Path,
) -> None:
    repo = _init_minimal_repo(tmp_path / "repo")
    store_dir = repo / ".ops" / "smartscripts"
    fleet_ops.materialize_fleet_skill("pre-pr-verify", store_dir)
    sdir = store_dir / "pre-pr-verify"

    v1_path = sdir / "v1.manifest.json"
    v1_data = json.loads(v1_path.read_text(encoding="utf-8"))
    v1_data["degraded"] = True
    v1_data["consecutive_failures"] = 1
    v1_path.write_text(json.dumps(v1_data, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    (sdir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": "pre-pr-verify",
                "active_version": 1,
                "health_state": "degraded",
                "degraded": True,
                "consecutive_failures": 1,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (sdir / "health.json").write_text(
        json.dumps(
            {
                "skill_id": "pre-pr-verify",
                "version": 1,
                "health_state": "degraded",
                "degraded": True,
                "consecutive_failures": 1,
                "last_failure_reason": "exit_code 124 != expected 0",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    canary_res = run_smartscript_canary(repo, store_dir=store_dir, heal=True)
    assert "pre-pr-verify" in canary_res["healed"]
    assert "pre-pr-verify" in canary_res["recovered"]
    assert canary_res["still_degraded"] == []

    # Both v1 and minted v2 must have degraded=False and intact SHA-256 seals.
    for ver in (1, 2):
        m = SmartScriptManifest.load(sdir / f"v{ver}.manifest.json")
        assert m.degraded is False
        assert m.consecutive_failures == 0
        ok, msg = m.verify_integrity(sdir / f"v{ver}_script.py")
        assert (ok, msg) == (True, "ok")

    doc = _check_smartscripts_integrity(repo, {})
    assert doc["status"] == "ok"


def test_canary_auto_enables_verified_fleet_and_keeps_broken_or_held_disabled(
    tmp_path: Path,
) -> None:
    repo = _init_minimal_repo(tmp_path / "repo")
    store_dir = repo / ".ops" / "smartscripts"
    fleet_ops.materialize_fleet_scripts(store_dir)

    def _set_manifest_flags(sid: str, **flags: object) -> None:
        mp = store_dir / sid / "v1.manifest.json"
        raw = json.loads(mp.read_text(encoding="utf-8"))
        raw.update(flags)
        mp.write_text(json.dumps(raw, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    # 1. Healthy + integrity-passing disabled fleet skill -> auto-enabled.
    _set_manifest_flags("ci-unblock", enabled=False)

    # 2. Tampered disabled fleet skill -> MUST stay disabled.
    _set_manifest_flags("seed-epic-tree", enabled=False)
    (store_dir / "seed-epic-tree" / "v1_script.py").write_text("# tampered\n", encoding="utf-8")

    # 3. Quarantined disabled fleet skill -> MUST stay disabled.
    _set_manifest_flags("shift-rotate", enabled=False)
    (store_dir / "shift-rotate" / "health.json").write_text(
        json.dumps({"skill_id": "shift-rotate", "health_state": "quarantined", "quarantined": True})
        + "\n",
        encoding="utf-8",
    )

    # 4. Retired disabled fleet skill -> MUST stay disabled.
    _set_manifest_flags("merge-closeout", enabled=False)
    retire_skill("merge-closeout", store_dir=store_dir, reason="operator_retired")

    # 5. Operator-held disabled fleet skill -> MUST stay disabled.
    _set_manifest_flags("retire-and-prune", enabled=False, rollback_reason="operator hold")

    # 6. rollback_disabled fleet skill -> MUST stay disabled.
    _set_manifest_flags("pre-pr-verify", enabled=False, rollback_disabled=True)

    result = run_smartscript_canary(repo, store_dir=store_dir, heal=True)
    by_id = {r["skill_id"]: r for r in result["reports"]}

    assert by_id["ci-unblock"]["recovered"] is True
    assert by_id["ci-unblock"]["auto_enabled"] is True
    assert SmartScriptManifest.load(store_dir / "ci-unblock" / "v1.manifest.json").enabled is True
    ok_ci, _ = SmartScriptManifest.load(store_dir / "ci-unblock" / "v1.manifest.json").verify_integrity(
        store_dir / "ci-unblock" / "v1_script.py"
    )
    assert ok_ci is True

    assert by_id["seed-epic-tree"]["recovered"] is False
    assert "integrity_failed" in by_id["seed-epic-tree"]["error"]
    assert SmartScriptManifest.load(store_dir / "seed-epic-tree" / "v1.manifest.json").enabled is False

    for kept_disabled in ("shift-rotate", "merge-closeout", "retire-and-prune", "pre-pr-verify"):
        assert SmartScriptManifest.load(store_dir / kept_disabled / "v1.manifest.json").enabled is False


def test_materialize_auto_enables_verified_healthy_fleet_only(tmp_path: Path) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    fleet_ops.materialize_fleet_scripts(store_dir)

    def _set_manifest_flags(sid: str, **flags: object) -> None:
        mp = store_dir / sid / "v1.manifest.json"
        raw = json.loads(mp.read_text(encoding="utf-8"))
        raw.update(flags)
        mp.write_text(json.dumps(raw, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    # Healthy integrity-passing disabled -> enabled.
    _set_manifest_flags("ci-unblock", enabled=False)
    # Tampered disabled -> remains disabled.
    _set_manifest_flags("seed-epic-tree", enabled=False)
    (store_dir / "seed-epic-tree" / "v1_script.py").write_text("# corrupt\n", encoding="utf-8")
    # Quarantined disabled -> remains disabled.
    _set_manifest_flags("shift-rotate", enabled=False)
    (store_dir / "shift-rotate" / "health.json").write_text(
        json.dumps({"skill_id": "shift-rotate", "health_state": "quarantined", "quarantined": True})
        + "\n",
        encoding="utf-8",
    )
    # Operator hold disabled -> remains disabled.
    _set_manifest_flags("merge-closeout", enabled=False, rollback_reason="manual pause")
    # Degraded disabled -> remains disabled until canary proves recovery.
    _set_manifest_flags("pre-pr-verify", enabled=False, degraded=True)

    summary = fleet_ops.materialize_fleet_scripts(store_dir, overwrite=False, refresh_if_stale=False)
    assert summary["ci-unblock"]["enabled"] is True
    assert summary["ci-unblock"]["changed"] is True
    assert SmartScriptManifest.load(store_dir / "ci-unblock" / "v1.manifest.json").verify_integrity(
        store_dir / "ci-unblock" / "v1_script.py"
    ) == (True, "ok")

    assert SmartScriptManifest.load(store_dir / "seed-epic-tree" / "v1.manifest.json").enabled is False
    assert SmartScriptManifest.load(store_dir / "shift-rotate" / "v1.manifest.json").enabled is False
    assert SmartScriptManifest.load(store_dir / "merge-closeout" / "v1.manifest.json").enabled is False
    assert SmartScriptManifest.load(store_dir / "pre-pr-verify" / "v1.manifest.json").enabled is False


def test_step_index_fallback_handles_missing_step_index_in_healer_and_canary(
    tmp_path: Path,
) -> None:
    assert _step_index_or_default({"kind": "shell"}, 3) == 3
    assert _step_index_or_default({"step_index": True}, 2) == 2
    assert _step_index_or_default({"step_index": 7}, 2) == 7

    class _PartialStep:
        step_kind = "shell"
        modality = "cli"
        action = "git"
        params = {"argv": ["git", "status"]}

    canary = SmartScriptCanary(tmp_path)
    assert canary.repo_root == tmp_path.resolve()
    assert _step_index_or_default(_PartialStep(), 4) == 4


def test_legacy_windows_backslash_path_preserved_on_nt(
    monkeypatch,
) -> None:
    import fractalpus.smartscripts.runtime as rt_mod

    raw = {
        "schema_version": "1.0",
        "skill_id": "win-path-skill",
        "workflow_name": "win-path-skill",
        "version": 1,
        "steps": [{"command": r'tool "C:\data\input.txt"', "kind": "shell"}],
    }
    # Scope os.name patch strictly to pure dict/shlex normalization (no pathlib.Path calls on POSIX CI).
    monkeypatch.setattr(rt_mod.os, "name", "nt")
    normalized, signed_missing = rt_mod._normalize_legacy_manifest_dict(
        raw, skill_id="win-path-skill", default_version=1
    )
    assert signed_missing is False
    assert normalized["steps"][0]["params"] == {"argv": ["tool", r"C:\data\input.txt"]}


def test_canary_aborts_healthy_auto_enable_on_concurrent_degradation(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _init_minimal_repo(tmp_path / "repo")
    store_dir = repo / ".ops" / "smartscripts"
    fleet_ops.materialize_fleet_skill("ci-unblock", store_dir)
    mp = store_dir / "ci-unblock" / "v1.manifest.json"
    raw = json.loads(mp.read_text(encoding="utf-8"))
    raw["enabled"] = False
    mp.write_text(json.dumps(raw, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    canary = SmartScriptCanary(repo, store_dir=store_dir)
    orig_load = canary.store.load_manifest

    def _degrade_during_load(sid: str, version: int | None = None):
        loaded = orig_load(sid, version)
        if sid == "ci-unblock" and version is None:
            (store_dir / "ci-unblock" / "health.json").write_text(
                json.dumps(
                    {
                        "skill_id": "ci-unblock",
                        "version": 1,
                        "health_state": "degraded",
                        "degraded": True,
                        "consecutive_failures": 1,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
        return loaded

    monkeypatch.setattr(canary.store, "load_manifest", _degrade_during_load)
    report = canary.probe_and_heal_skill("ci-unblock", heal=True)
    assert report.recovered is False
    assert report.auto_enabled is False
    assert "aborted_concurrent_state_change: degraded" in report.error
    assert SmartScriptManifest.load(mp).enabled is False


def test_canary_write_failure_does_not_report_auto_enabled_and_tolerates_bad_utf8_v1(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = _init_minimal_repo(tmp_path / "repo")
    store_dir = repo / ".ops" / "smartscripts"
    fleet_ops.materialize_fleet_skill("ci-unblock", store_dir)
    sdir = store_dir / "ci-unblock"
    mp = sdir / "v1.manifest.json"
    raw = json.loads(mp.read_text(encoding="utf-8"))
    raw["enabled"] = False
    mp.write_text(json.dumps(raw, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    # Fail at the real OS rename boundary when persisting v1.manifest.json (zero private-helper mocks).
    orig_replace = os.replace

    def _fail_manifest_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst) == mp:
            raise OSError("simulated disk full")
        orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", _fail_manifest_replace)
    canary = SmartScriptCanary(repo, store_dir=store_dir)
    report = canary.probe_and_heal_skill("ci-unblock", heal=True)
    assert report.auto_enabled is False
    assert SmartScriptManifest.load(mp).enabled is False

    # Corrupt UTF-8 bytes in inactive v1.manifest.json must not crash recovery of v2.
    monkeypatch.setattr(os, "replace", orig_replace)
    v2, v2_src = fleet_ops.build_fleet_manifest("ci-unblock", version=2)
    (sdir / "v2_script.py").write_text(v2_src, encoding="utf-8")
    v2.save(sdir / "v2.manifest.json")
    (sdir / "active.json").write_text(
        json.dumps({"skill_id": "ci-unblock", "active_version": 2, "health_state": "healthy"})
        + "\n",
        encoding="utf-8",
    )
    mp.write_bytes(b"\xff\xfeinvalid-utf8")
    ok_enable = canary._write_healthy_state_locked(
        sdir, "ci-unblock", 2, sdir / "v2.manifest.json", repaired=False, auto_enable_fleet=True
    )
    assert ok_enable is False


def test_schema_default_dry_run_executes_live_and_records_cerebellum_trajectory(
    tmp_path: Path,
) -> None:
    """Honor schema-default dry_run=True when omitted; execute live and record cerebellum trajectory on explicit dry_run=False."""
    from fractalpus.smartscripts.compiler import InputParamSpec
    from fractalpus.smartscripts.runtime import SmartScriptRuntime

    repo = _init_minimal_repo(tmp_path / "repo")
    store_dir = repo / ".ops" / "smartscripts"
    cerebellum_dir = repo / ".ops" / "cerebellum"
    sdir = store_dir / "live-default-skill"
    sdir.mkdir(parents=True, exist_ok=True)

    step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="python",
        params={"argv": [sys.executable, "-c", "print('live-ok')"]},
        avg_tokens_used=120,
    )
    manifest = SmartScriptManifest(
        skill_id="live-default-skill",
        workflow_name="Live Default Skill",
        version=1,
        schema_version="2.1",
        manifest_schema_version="2.1",
        input_schema=[
            InputParamSpec(
                name="dry_run",
                param_type="bool",
                required=False,
                default=True,
            )
        ],
        steps=[step],
        compiled_at_utc="2026-12-28T00:00:00Z",
        script_filename="v1_script.py",
        enabled=True,
        provenance="live_execution",
    )
    src = generate_script_source(manifest)
    manifest.script_sha256 = _sha256_hex(src)
    manifest.manifest_sha256 = manifest.compute_sha256()
    (sdir / "v1_script.py").write_text(src, encoding="utf-8")
    manifest.save(sdir / "v1.manifest.json")
    (sdir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": "live-default-skill",
                "active_version": 1,
                "health_state": "healthy",
                "degraded": False,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    rt = SmartScriptRuntime(store_dir=store_dir)

    # 1. Explicit dry_run=True -> dry_run receipt, NO cerebellum trajectory recorded.
    dry_kw = rt.run("live-default-skill", {}, dry_run=True, repo_root=repo)
    assert dry_kw.success is True
    assert dry_kw.execution_mode == "dry_run"
    assert dry_kw.hit_or_miss == "dry_run"
    traj_log = cerebellum_dir / "trajectories.jsonl"
    assert not traj_log.exists()

    # 2. Explicit inputs={"dry_run": True} -> dry_run receipt, NO cerebellum trajectory recorded.
    dry_in = rt.run(
        "live-default-skill",
        {"dry_run": True},
        repo_root=repo,
    )
    assert dry_in.success is True
    assert dry_in.execution_mode == "dry_run"
    assert dry_in.hit_or_miss == "dry_run"
    assert not traj_log.exists()

    # 3. No dry_run passed with schema default=True -> fail-safe dry_run, NO cerebellum trajectory recorded.
    dry_default = rt.run("live-default-skill", {}, repo_root=repo)
    assert dry_default.success is True
    assert dry_default.execution_mode == "dry_run"
    assert dry_default.hit_or_miss == "dry_run"
    assert not traj_log.exists()

    # 4. Explicit opt-in inputs={"dry_run": False} -> LIVE execution + receipt + trajectory.
    live = rt.run("live-default-skill", {"dry_run": False}, repo_root=repo)
    assert live.success is True
    assert live.execution_mode == "system1"
    assert live.hit_or_miss == "hit"

    receipts_log = rt.receipt_log_path
    assert receipts_log.is_file()
    receipt_rows = [json.loads(line) for line in receipts_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r.get("receipt_id") == live.receipt_id and r.get("execution_mode") == "system1" for r in receipt_rows)

    assert traj_log.is_file()
    traj_rows = [json.loads(line) for line in traj_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(traj_rows) == 1
    assert traj_rows[0]["workflow_name"] == "live-default-skill"
    assert traj_rows[0]["verified"] is True
    assert traj_rows[0]["metadata"]["receipt_id"] == live.receipt_id
    assert traj_rows[0]["steps"][0]["modality"] == "cli"
    assert traj_rows[0]["steps"][0]["action"] == "exec"
    assert traj_rows[0]["steps"][0]["metadata"]["smartscript_action"] == "python"
    recorded_argv = traj_rows[0]["steps"][0]["cli_anchor"]["argv"]
    assert recorded_argv[1:] == ["-c", "print('live-ok')"]
    assert "python" in recorded_argv[0].lower()
    assert "Users" not in recorded_argv[0]


def test_scar_mutant_parity_bench_lazy_shim_delegates_to_benchmarks() -> None:
    import benchmarks.smartscripts.scar_mutant_parity_bench as real_bench
    from fractalpus.smartscripts import scar_mutant_parity_bench as shim

    assert shim.DEFAULT_MUTATION_THRESHOLD == real_bench.DEFAULT_MUTATION_THRESHOLD
    assert shim.evaluate_scar_contract is real_bench.evaluate_scar_contract
    assert shim.run_scar_mutation_check is real_bench.run_scar_mutation_check
    assert "evaluate_scar_contract" in dir(shim)
    assert "run_scar_mutation_check" in dir(shim)


