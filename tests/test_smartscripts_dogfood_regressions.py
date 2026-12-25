"""Targeted regression tests for the 6 SmartScripts JIT dogfood fixes (#1578).

Covers:
1. Bug 1: `_resolve_dot_path` root `"inputs"` / `"outputs"` support for zero-input workflows,
   while `non_empty` on empty containers and unknown roots still fail, plus end-to-end compile+run.
2. Bug 2: `recorder.py` multi-step CLI `total_latency_ms` calculation and malformed/missing fallback.
3. Bug 3: Auto-disambiguation of fleet skill collisions (`pre_pr_verify` -> `pre-pr-verify-jit-<6hex>`)
   while explicit `skill_id="pre-pr-verify"` is still rejected with `shadows_builtin_fleet_skill`.
4. Bug 4: `miner.py` native WAL `RecordedTrajectory` parsing (expands non-assertion steps,
   preserves distinct command signatures, skips assertions, preserves `execution_provenances`).
5. Bug 5: `.miner_cursor.json` isolation across `--store-dir`s when no explicit `cursor_path` is passed.
6. Bug 6: `--jev` fallback diagnostics (`jev_fallback_reason`) and WAL `compile --json` top-level `skill_id`.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import miner as miner_mod
from fractalpus.smartscripts._primitives import (
    SkillCondition,
    _evaluate_condition,
    _resolve_dot_path,
)
from fractalpus.smartscripts.compiler import (
    SmartScriptCompiler,
    _write_version_artifacts,
    generate_script_source,
)
from fractalpus.smartscripts.recorder import (
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    TrajectoryRecorder,
    _session_file_path,
    append_session_step,
    finish_session,
    load_wal,
    start_session,
)
from fractalpus.smartscripts.runtime import SmartScriptRuntime, shadow_verify_skill

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Invoke `python -m fractalpus.smartscripts` as a real subprocess."""
    return subprocess.run(
        [sys.executable, "-m", "fractalpus.smartscripts", *args],
        shell=False,
        capture_output=True,
        text=True,
        cwd=str(cwd or REPO_ROOT),
        timeout=30,
    )


def _record_live_workflow(
    wal_path: Path,
    workflow_name: str,
    commands: list[list[str]],
    *,
    runs: int = 3,
    provenance: str = PROVENANCE_LIVE,
    inputs: dict[str, Any] | None = None,
) -> None:
    """Record ``runs`` verified trajectories executing real Python commands."""
    for _ in range(runs):
        rec = TrajectoryRecorder(
            workflow_name=workflow_name,
            wal_path=wal_path,
            inputs=inputs if inputs is not None else {},
            provenance=provenance,
        )
        for cmd in commands:
            step = rec.run_shell(cmd, cwd=REPO_ROOT, timeout_s=15.0, expected_exit_code=0)
            assert step.succeeded, f"step failed: {cmd} stderr={step.stderr}"
        rec.finish(verified=True)


# ---------------------------------------------------------------------------
# Bug 1: Zero-input precondition / postcondition root path resolution
# ---------------------------------------------------------------------------


def test_bug1_resolve_dot_path_roots_and_rejection() -> None:
    ctx: dict[str, Any] = {"inputs": {}, "outputs": {}}

    found_in, val_in = _resolve_dot_path(ctx, "inputs")
    assert found_in is True
    assert val_in == {}

    found_out, val_out = _resolve_dot_path(ctx, "outputs")
    assert found_out is True
    assert val_out == {}

    ok_exists, reason_exists = _evaluate_condition(
        SkillCondition(name="pre_inputs", field_path="inputs", operator="exists"),
        ctx,
    )
    assert ok_exists is True
    assert reason_exists == ""

    ok_out_exists, reason_out_exists = _evaluate_condition(
        SkillCondition(name="post_outputs", field_path="outputs", operator="exists"),
        ctx,
    )
    assert ok_out_exists is True
    assert reason_out_exists == ""

    # non_empty on empty dict must still fail
    ok_non_empty, reason_non_empty = _evaluate_condition(
        SkillCondition(name="pre_non_empty", field_path="inputs", operator="non_empty"),
        ctx,
    )
    assert ok_non_empty is False
    assert "empty" in reason_non_empty

    # Unknown roots must still fail
    for bad_path in ("secret", "secret.x", "env.TOKEN", ""):
        found_bad, val_bad = _resolve_dot_path(
            {"inputs": {}, "outputs": {}, "secret": {"x": "leaked"}},
            bad_path,
        )
        assert found_bad is False, f"expected {bad_path!r} to be rejected"
        assert val_bad is None


def test_bug1_zero_input_workflow_compile_and_run_system1(tmp_path: Path) -> None:
    wal_path = tmp_path / "trajectories.wal.jsonl"
    store_dir = tmp_path / "store"
    commands = [
        [sys.executable, "-c", "import sys; print('step1-ok'); sys.exit(0)"],
        [sys.executable, "-c", "import sys; print('step2-ok'); sys.exit(0)"],
    ]
    _record_live_workflow(wal_path, "zero_input_smoke", commands, runs=3, inputs={})

    compiler = SmartScriptCompiler(min_verified_runs=3, require_live_provenance=True)
    manifest, _script = compiler.compile_from_wal(
        wal_path,
        "zero_input_smoke",
        out_dir=store_dir,
    )
    assert manifest.preconditions
    assert manifest.postconditions

    verify = shadow_verify_skill(
        manifest.skill_id,
        store_dir=store_dir,
        auto_activate=True,
    )
    assert verify["verified"] is True
    assert verify["auto_activated"] is True

    rt = SmartScriptRuntime(store_dir)
    receipt = rt.run(manifest.skill_id, {}, auto_heal=False)
    assert receipt.success is True
    assert receipt.execution_mode == "system1"
    assert receipt.hit_or_miss == "hit"
    assert receipt.tokens_used == 0


# ---------------------------------------------------------------------------
# Bug 2: recorder.py multi-step CLI total_latency_ms
# ---------------------------------------------------------------------------


def test_bug2_finish_session_latency_realistic_and_fallback(tmp_path: Path) -> None:
    wal_path = tmp_path / "wal.jsonl"
    session_dir = tmp_path / "sessions"

    # Normal multi-step session with measurable sleep in a real step
    sess = start_session(
        "latency_check",
        session_dir=session_dir,
        wal_path=wal_path,
        inputs={},
        provenance=PROVENANCE_LIVE,
    )
    step1 = append_session_step(
        sess["session_id"],
        session_dir=session_dir,
        argv=[sys.executable, "-c", "import time; time.sleep(0.08); print('ok1')"],
        cwd=tmp_path,
    )
    step2 = append_session_step(
        sess["session_id"],
        session_dir=session_dir,
        argv=[sys.executable, "-c", "import time; time.sleep(0.05); print('ok2')"],
        cwd=tmp_path,
    )
    traj = finish_session(sess["session_id"], session_dir=session_dir, verified=True)
    step_sum = float(step1.latency_ms) + float(step2.latency_ms)
    assert step_sum >= 80.0
    assert traj.total_latency_ms >= step_sum - 0.01

    # Fallback when started_at_utc is missing or malformed
    for bad_ts in ("", "not-a-timestamp", None):
        sess_bad = start_session(
            "latency_fallback",
            session_dir=session_dir,
            wal_path=wal_path,
            inputs={},
            provenance=PROVENANCE_LIVE,
        )
        s_bad = append_session_step(
            sess_bad["session_id"],
            session_dir=session_dir,
            argv=[sys.executable, "-c", "import time; time.sleep(0.06); print('ok')"],
            cwd=tmp_path,
        )
        session_file = _session_file_path(session_dir, sess_bad["session_id"])
        raw = json.loads(session_file.read_text(encoding="utf-8"))
        if bad_ts is None:
            raw.pop("started_at_utc", None)
        else:
            raw["started_at_utc"] = bad_ts
        session_file.write_text(json.dumps(raw), encoding="utf-8")

        traj_bad = finish_session(sess_bad["session_id"], session_dir=session_dir, verified=True)
        assert traj_bad.total_latency_ms >= round(float(s_bad.latency_ms), 3) - 0.01
        assert traj_bad.total_latency_ms >= 40.0

    rows = load_wal(wal_path)
    assert len(rows) == 4


# ---------------------------------------------------------------------------
# Bug 3: Fleet skill collision auto-disambiguation & explicit shadow rejection
# ---------------------------------------------------------------------------


def test_bug3_fleet_collision_disambiguates_but_explicit_shadow_rejected(tmp_path: Path) -> None:
    wal_path = tmp_path / "wal.jsonl"
    store_dir = tmp_path / "store"
    commands = [
        [sys.executable, "-c", "import sys; print('check-1'); sys.exit(0)"],
        [sys.executable, "-c", "import sys; print('check-2'); sys.exit(0)"],
    ]
    _record_live_workflow(wal_path, "pre_pr_verify", commands, runs=3, inputs={})

    compiler = SmartScriptCompiler(min_verified_runs=3, require_live_provenance=True)
    manifest, _script = compiler.compile_from_wal(
        wal_path,
        "pre_pr_verify",
        out_dir=store_dir,
    )
    expected_hash = hashlib.sha256(b"pre_pr_verify").hexdigest()[:6]
    assert manifest.skill_id == f"pre-pr-verify-jit-{expected_hash}"
    assert re.fullmatch(r"pre-pr-verify-jit-[0-9a-f]{6}", manifest.skill_id)

    verify_ok = shadow_verify_skill(
        manifest.skill_id,
        store_dir=store_dir,
        auto_activate=True,
        allow_synthetic=False,
    )
    assert verify_ok["verified"] is True
    assert verify_ok["auto_activated"] is True

    # Explicit manifest colliding with built-in fleet skill must still be rejected.
    shadow_store = tmp_path / "shadow_store"
    shadow_manifest = manifest.from_dict(manifest.to_dict())
    shadow_manifest.skill_id = "pre-pr-verify"
    shadow_script = generate_script_source(shadow_manifest, store_dir=shadow_store)
    shadow_manifest.script_sha256 = hashlib.sha256(shadow_script.encode("utf-8")).hexdigest()
    shadow_manifest.manifest_sha256 = shadow_manifest.compute_sha256()
    _write_version_artifacts(shadow_store, shadow_manifest, shadow_script, active_reason="test")

    verify_blocked = shadow_verify_skill(
        "pre-pr-verify",
        store_dir=shadow_store,
        auto_activate=True,
        allow_synthetic=False,
    )
    assert verify_blocked["verified"] is False
    assert verify_blocked["reason"] == "shadows_builtin_fleet_skill"


# ---------------------------------------------------------------------------
# Bug 4: miner.py native WAL RecordedTrajectory parsing
# ---------------------------------------------------------------------------


def _write_wal_row(
    fh: Any,
    trajectory_id: str,
    workflow_name: str,
    steps: list[dict[str, Any]],
    *,
    provenance: str = PROVENANCE_LIVE,
) -> None:
    row = {
        "trajectory_id": trajectory_id,
        "workflow_name": workflow_name,
        "provenance": provenance,
        "started_at_utc": "2026-12-25T00:00:00.000000Z",
        "timestamp_utc": "2026-12-25T00:00:05.000000Z",
        "steps": steps,
    }
    fh.write(json.dumps(row) + "\n")


def test_bug4_miner_parses_native_wal_trajectories(tmp_path: Path) -> None:
    wal_path = tmp_path / "trajectories.wal.jsonl"
    store_dir = tmp_path / "store_mined"

    steps_template = [
        {
            "step_index": 0,
            "step_kind": "shell",
            "action": "git",
            "params": {"argv": ["git", "status"]},
            "exit_code": 0,
            "succeeded": True,
            "latency_ms": 12.5,
            "stdout_sha256": "aaa",
        },
        {
            "step_index": 1,
            "step_kind": "assertion",
            "action": "assert_exit_zero",
            "params": {},
            "exit_code": 0,
            "succeeded": True,
            "latency_ms": 0.1,
            "stdout_sha256": "",
        },
        {
            "step_index": 2,
            "step_kind": "shell",
            "action": "git",
            "params": {"argv": ["git", "diff"]},
            "exit_code": 0,
            "succeeded": True,
            "latency_ms": 15.0,
            "stdout_sha256": "bbb",
        },
    ]

    with wal_path.open("w", encoding="utf-8", newline="\n") as fh:
        _write_wal_row(fh, "traj-1", "inspect_git", steps_template, provenance=PROVENANCE_LIVE)
        _write_wal_row(fh, "traj-2", "inspect_git", steps_template, provenance=PROVENANCE_SYNTHETIC)

    res = miner_mod.mine_traces(
        wal_path,
        store_dir=store_dir,
        min_support=2,
        min_success=0.85,
        max_freedom=0.35,
        no_jev=True,
        use_jev=False,
    )
    # 2 trajectories x 2 non-assertion steps = 4 expanded events
    assert res["events_read"] == 4
    assert res["admitted_count"] >= 1

    pair_motifs = [
        m for m in res["admitted"] if m["signatures"] == ["git status", "git diff"]
    ]
    assert len(pair_motifs) == 1
    motif = pair_motifs[0]
    assert motif["support"] == 2
    assert motif["provenance"]["execution_provenances"] == [
        PROVENANCE_LIVE,
        PROVENANCE_SYNTHETIC,
    ]
    assert "assert_exit_zero" not in motif["signatures"]


# ---------------------------------------------------------------------------
# Bug 5: .miner_cursor.json isolation across store_dirs
# ---------------------------------------------------------------------------


def test_bug5_miner_cursor_isolated_per_store_dir(tmp_path: Path) -> None:
    wal_dir = tmp_path / "wal_shared"
    wal_dir.mkdir()
    wal_path = wal_dir / "trajectories.wal.jsonl"
    store_a = tmp_path / "store_a"
    store_b = tmp_path / "store_b"

    steps = [
        {
            "step_index": 0,
            "step_kind": "shell",
            "action": "python",
            "params": {"argv": ["python", "-V"]},
            "exit_code": 0,
            "succeeded": True,
            "latency_ms": 5.0,
            "stdout_sha256": "111",
        },
        {
            "step_index": 1,
            "step_kind": "shell",
            "action": "python",
            "params": {"argv": ["python", "-c", "print(1)"]},
            "exit_code": 0,
            "succeeded": True,
            "latency_ms": 6.0,
            "stdout_sha256": "222",
        },
    ]
    with wal_path.open("w", encoding="utf-8", newline="\n") as fh:
        _write_wal_row(fh, "traj-a", "py_info", steps)
        _write_wal_row(fh, "traj-b", "py_info", steps)

    res_a = miner_mod.mine_traces(wal_path, store_dir=store_a, min_support=2, no_jev=True)
    res_b = miner_mod.mine_traces(wal_path, store_dir=store_b, min_support=2, no_jev=True)

    assert Path(res_a["cursor_path"]) == store_a / miner_mod.CURSOR_FILENAME
    assert Path(res_b["cursor_path"]) == store_b / miner_mod.CURSOR_FILENAME
    assert not (wal_dir / miner_mod.CURSOR_FILENAME).exists()
    assert res_a["bytes_read"] == res_b["bytes_read"] > 0
    assert res_a["events_read"] == 4
    assert res_b["events_read"] == 4


# ---------------------------------------------------------------------------
# Bug 6: --jev fallback diagnostics & WAL compile --json top-level skill_id
# ---------------------------------------------------------------------------


def test_bug6_jev_fallback_reason_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    sigs = ["python scripts/a.py", "python scripts/b.py"]

    # 1. no_jev=True omits fallback reason
    _label, src, reason = miner_mod._label_motif_with_reason("motif-1", sigs, use_jev=True, no_jev=True)
    assert src == "deterministic"
    assert reason == ""

    # 2. Adapter is None
    monkeypatch.setattr(miner_mod, "_jev_ask_pack", None)
    monkeypatch.setattr(miner_mod, "_jev_import_error", "ModuleNotFoundError: no jev")
    _label, src, reason = miner_mod._label_motif_with_reason("motif-1", sigs, use_jev=True, no_jev=False)
    assert src == "deterministic_fallback"
    assert "jev_adapter_unavailable" in reason
    assert "ModuleNotFoundError" in reason

    # 3. Adapter raises
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("jev timeout")

    monkeypatch.setattr(miner_mod, "_jev_ask_pack", _boom)
    _label, src, reason = miner_mod._label_motif_with_reason("motif-1", sigs, use_jev=True, no_jev=False)
    assert src == "deterministic_fallback"
    assert "RuntimeError" in reason
    assert "jev timeout" in reason

    # 4. Adapter returns error dict
    monkeypatch.setattr(miner_mod, "_jev_ask_pack", lambda *_a, **_kw: {"error": "daemon_offline"})
    _label, src, reason = miner_mod._label_motif_with_reason("motif-1", sigs, use_jev=True, no_jev=False)
    assert src == "deterministic_fallback"
    assert "jev_error_response" in reason
    assert "daemon_offline" in reason

    # 5. Adapter returns invalid label
    monkeypatch.setattr(miner_mod, "_jev_ask_pack", lambda *_a, **_kw: {"label": ""})
    _label, src, reason = miner_mod._label_motif_with_reason("motif-1", sigs, use_jev=True, no_jev=False)
    assert src == "deterministic_fallback"
    assert "jev_invalid_label" in reason


def test_bug6_cli_wal_compile_json_has_top_level_skill_id(tmp_path: Path) -> None:
    wal_path = tmp_path / "wal.jsonl"
    store_dir = tmp_path / "store"
    commands = [
        [sys.executable, "-c", "import sys; print('alpha'); sys.exit(0)"],
        [sys.executable, "-c", "import sys; print('beta'); sys.exit(0)"],
    ]
    _record_live_workflow(wal_path, "pre_pr_verify", commands, runs=3, inputs={})

    proc = _run_cli(
        "compile",
        "--workflow",
        "pre_pr_verify",
        "--wal",
        str(wal_path),
        "--store-dir",
        str(store_dir),
        "--min-runs",
        "3",
        "--require-live",
        "--json",
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert "skill_id" in payload
    assert payload["skill_id"] == payload["manifest"]["skill_id"]
    assert payload["skill_id"].startswith("pre-pr-verify-jit-")
