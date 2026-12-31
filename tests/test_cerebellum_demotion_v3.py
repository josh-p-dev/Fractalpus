"""Behavioral verification tests for M5 Lane B: Procedural Cerebellum v3 & Action-Space Demotion.

Covers the frozen M5 Lane B contract:
1. Multi-workflow distillation (3+ repeated GUI workflows, >=2 runs each) with
   auto-demotion, SHA-256 sealing, and <40ms $0 steady-state replay.
2. Real filesystem & CLI equivalence proof via ``DemotionEquivalenceVerifier`` /
   ``verify_demotion_equivalence`` (SHA-256 hashes, directory entries, exit codes,
   structured outputs, postconditions) plus fail-closed mismatch rejection.
3. ``GhostHandsModalityRouter`` demoted CLI/FS short-circuit via ``demotion_handler`` and
   ``cerebellum_runner``, miss fall-through, Hosted-Jev ``execution_kind`` tagging,
   and strict origin / Tier-B / KillSwitch ordering before any short-circuit.
4. 100% fail-closed Tier-B quarantine, injection, path traversal, absolute escape,
   secret-path, and destructive-command blocking (executors never invoked).
5. Hosted-Jev honesty checks across steady-state local replay, local anchor-ring
   self-healing, and hosted ``jev-1.16.0`` drift healing (SSOT pricing match).
6. ``DEFAULT_DEMOTION_RULES`` coverage and ``{{param}}`` template preservation.

All imagery and workspace data are synthesized in-memory or inside ``tmp_path``
(Hard Privacy Rail: zero real captures, secrets, or machine-local paths).
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from typing import Any

import pytest

import fractalpus.smartscripts as smartscripts
from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.ghost_hands.cerebellum_daemon import (
    CerebellumDistillerDaemon,
    LiveTrajectoryRecorder,
    PlaybookStore,
    SelfHealingReplayRunner,
)
from fractalpus.ghost_hands.element_store import ElementStore
from fractalpus.ghost_hands.errors import (
    AuthGateError,
    BlockedOriginError,
    KillSwitchError,
    PermissionDeniedError,
    RetryableUIError,
)
from fractalpus.ghost_hands.grounding_cascade import EXECUTION_KIND_LOCAL
from fractalpus.ghost_hands.modality_router import (
    GhostHandsModalityRouter,
    GhostHandsTier,
)
from fractalpus.ghost_hands.native_bridge import NativeBridge
from fractalpus.ghost_hands.pool_scheduler import PoolScheduler
from fractalpus.ghost_hands.tier_policy import TierPolicy
from fractalpus.smartscripts._primitives import SkillCondition
from fractalpus.smartscripts.cerebellum_compiler import (
    DEFAULT_DEMOTION_RULES,
    ActionSpaceDemotionCompiler,
    DemotionEquivalenceReceipt,
    DemotionEquivalenceVerifier,
    verify_demotion_equivalence,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    DEFAULT_LOCAL_REPLAY_SLA_MS,
    HOSTED_JEV_VISION_EXECUTION_KIND,
    CliAnchor,
    DesktopAnchor,
    PlaybookVerificationReceipt,
    TrajectoryStep,
    compute_anchor_ring_fingerprints,
)


# ---------------------------------------------------------------------------
# Helpers (In-Memory Synthetic Scenes & GUI Step Builders)
# ---------------------------------------------------------------------------


def _dstep(
    idx: int,
    action: str,
    *,
    window: str = "VS Code",
    process: str = "code.exe",
    uia_name: str = "",
    uia_id: str = "",
    params: dict[str, Any] | None = None,
    postconditions: list[SkillCondition] | None = None,
    expected_outputs: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
) -> TrajectoryStep:
    return TrajectoryStep(
        step_index=idx,
        modality="desktop",
        action=action,
        params=dict(params or {}),
        desktop_anchor=DesktopAnchor(
            window_title_pattern=window,
            process_name=process,
            uia_name=uia_name,
            uia_automation_id=uia_id,
        ),
        postconditions=list(postconditions or []),
        expected_outputs=dict(expected_outputs or {}),
        succeeded=True,
        metadata=dict(metadata or {}),
    )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _draw_rect(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    w: int,
    h: int,
    color: tuple[int, int, int],
) -> None:
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(width, x + w), min(height, y + h)
    if x1 <= x0 or y1 <= y0:
        return
    stride = width * 3
    row = bytes(color) * (x1 - x0)
    for py in range(y0, y1):
        start = py * stride + x0 * 3
        buf[start : start + len(row)] = row


def _draw_glyph(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    size: int,
    pattern_id: int,
    bg: tuple[int, int, int],
    fg: tuple[int, int, int],
) -> None:
    _draw_rect(buf, width, height, x, y, size, size, bg)
    m = max(2, size // 6)
    cell = max(2, (size - 2 * m) // 3)
    masks = (0b101100011, 0b011010110, 0b110001101, 0b100111010, 0b010101111)
    mask = masks[pattern_id % len(masks)]
    for r in range(3):
        for c in range(3):
            if (mask >> (r * 3 + c)) & 1:
                _draw_rect(buf, width, height, x + m + c * cell, y + m + r * cell, cell, cell, fg)


def _synth_toolbar_scene(
    width: int,
    height: int,
    *,
    target_xy: tuple[int, int],
    target_size: int = 30,
    target_pattern: int = 2,
    siblings: list[tuple[int, int, int, int]] | None = None,
) -> tuple[tuple[int, int, bytes], tuple[int, int, int, int], list[dict[str, Any]]]:
    buf = bytearray(bytes((232, 236, 242)) * (width * height))
    sib_meta: list[dict[str, Any]] = []
    for sx, sy, ssize, spat in (siblings or []):
        _draw_glyph(buf, width, height, sx, sy, ssize, spat, (58, 72, 92), (235, 240, 246))
        sib_meta.append({"bbox": (sx, sy, ssize, ssize), "role": "button", "label": f"sib_{spat}"})
    tx, ty = target_xy
    _draw_glyph(buf, width, height, tx, ty, target_size, target_pattern, (34, 62, 120), (245, 248, 255))
    return (width, height, bytes(buf)), (tx, ty, target_size, target_size), sib_meta


def _record_gui_workflow(
    recorder: LiveTrajectoryRecorder,
    workflow_name: str,
    runs_steps: list[list[TrajectoryStep]],
) -> list[str]:
    tids: list[str] = []
    for run_idx, steps in enumerate(runs_steps):
        tid = recorder.start_trajectory(
            workflow_name,
            inputs={"run": run_idx},
            provenance="live_execution",
            source_tier="system2_llm",
        )
        for step in steps:
            recorder.record_step(
                tid,
                modality=step.modality,
                action=step.action,
                params=step.params,
                desktop_anchor=step.desktop_anchor,
                cli_anchor=step.cli_anchor,
                browser_anchor=step.browser_anchor,
                expected_outputs=step.expected_outputs,
                outputs=step.outputs or {"ok": True},
                metadata=step.metadata,
            )
        traj = recorder.finish_trajectory(tid, outputs={"ok": True}, verified=True)
        tids.append(traj.trajectory_id)
    return tids


def _make_router_deps(
    tmp_path: Path,
    *,
    allowed_origins: tuple[str, ...] = ("https://app.example.test",),
    kill_switch_path: Path | None = None,
    enable_tier_policy: bool = True,
) -> tuple[ElementStore, NativeBridge, PoolScheduler, TierPolicy | None]:
    store = ElementStore(tmp_path / "elements.db")
    bridge = NativeBridge(allowed_origins=allowed_origins)
    ks_path = kill_switch_path or (tmp_path / ".ops" / "ghost_hands_kill_switch")
    policy = (
        TierPolicy(
            repo_root=tmp_path,
            kill_switch_path=ks_path,
            allowlisted_origins=allowed_origins,
        )
        if enable_tier_policy
        else None
    )
    scheduler = PoolScheduler(
        tmp_path / "scheduler.db",
        paid_budget_usd=1.0,
        kill_switch=(lambda: ks_path.exists()) if ks_path else None,
    )
    return store, bridge, scheduler, policy


# ---------------------------------------------------------------------------
# 1. Multi-Workflow Distillation & <40ms $0 Replay
# ---------------------------------------------------------------------------


def test_smartscripts_sla_constants_and_reexports() -> None:
    assert DEFAULT_LOCAL_REPLAY_SLA_MS == 40.0
    assert smartscripts.DEFAULT_LOCAL_REPLAY_SLA_MS == 40.0
    assert smartscripts.DemotionEquivalenceReceipt is DemotionEquivalenceReceipt
    assert smartscripts.DemotionEquivalenceVerifier is DemotionEquivalenceVerifier
    assert smartscripts.verify_demotion_equivalence is verify_demotion_equivalence

    fast_receipt = PlaybookVerificationReceipt(
        playbook_id="pb-fast",
        version=1,
        playbook_sha256="a" * 64,
        verified=True,
        dry_run=False,
        elapsed_ms=12.5,
        under_50ms_sla=True,
        tokens_used=0,
        estimated_cost_usd=0.0,
        execution_tier="local_deterministic_smartscript",
        steps_executed=1,
        postconditions_passed=0,
        postconditions_total=0,
        under_40ms_sla=True,
    )
    assert fast_receipt.under_40ms_sla is True
    assert fast_receipt.to_dict()["under_40ms_sla"] is True
    assert PlaybookVerificationReceipt.from_dict(fast_receipt.to_dict()).under_40ms_sla is True
    # Legacy dict without under_40ms_sla derives it from elapsed_ms < 40.0.
    legacy_fast = fast_receipt.to_dict()
    legacy_fast.pop("under_40ms_sla", None)
    assert PlaybookVerificationReceipt.from_dict(legacy_fast).under_40ms_sla is True

    slow_receipt = PlaybookVerificationReceipt(
        playbook_id="pb-slow",
        version=1,
        playbook_sha256="b" * 64,
        verified=True,
        dry_run=False,
        elapsed_ms=42.0,
        under_50ms_sla=True,
        tokens_used=0,
        estimated_cost_usd=0.0,
        execution_tier="local_deterministic_smartscript",
        steps_executed=1,
        postconditions_passed=0,
        postconditions_total=0,
        under_40ms_sla=False,
    )
    assert slow_receipt.under_40ms_sla is False
    # Legacy dict without under_40ms_sla derives it from elapsed_ms.
    legacy_dict = slow_receipt.to_dict()
    legacy_dict.pop("under_40ms_sla", None)
    assert PlaybookVerificationReceipt.from_dict(legacy_dict).under_40ms_sla is False


def test_multi_workflow_distillation_auto_demotes_seals_and_replays_under_40ms_zero_cost(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / ".ops" / "cerebellum"
    recorder = LiveTrajectoryRecorder(state_dir=state_dir, repo_root=tmp_path)

    # Workflow 1: IDE File Open dialog -> fs_read (2 live runs)
    wf1_runs = [
        [
            _dstep(0, "hotkey", uia_name="Open File", params={"keys": "ctrl+o"}),
            _dstep(1, "type", uia_name="File Path", params={"text": path}),
            _dstep(2, "hotkey", uia_name="Confirm Open", params={"keys": "enter"}),
        ]
        for path in ("docs/alpha.md", "docs/beta.md")
    ]
    # Workflow 2: Source Control Status click -> git status CLI (2 live runs)
    wf2_runs = [
        [
            _dstep(0, "click", uia_name="Git Status Refresh", uia_id="scm.status"),
        ]
        for _ in range(2)
    ]
    # Workflow 3: Integrated Terminal GUI sequence -> cli exec (2 live runs)
    wf3_runs = [
        [
            _dstep(0, "click", window="Integrated Terminal", uia_name="Terminal Pane"),
            _dstep(1, "type", window="Integrated Terminal", params={"text": cmd}),
            _dstep(2, "hotkey", window="Integrated Terminal", params={"keys": "enter"}),
        ]
        for cmd in ("pytest tests/unit -q", "pytest tests/smoke -q")
    ]

    _record_gui_workflow(recorder, "wf_file_open", wf1_runs)
    _record_gui_workflow(recorder, "wf_git_status", wf2_runs)
    _record_gui_workflow(recorder, "wf_terminal_pytest", wf3_runs)

    daemon = CerebellumDistillerDaemon(
        recorder=recorder,
        state_dir=state_dir,
        repo_root=tmp_path,
        min_support=2,
        auto_demote_gui=True,
        verify_demotion_equivalence=True,
        sla_ms=DEFAULT_LOCAL_REPLAY_SLA_MS,
    )
    cycle = daemon.run_distillation_cycle()
    cycle_dict = cycle.to_dict()

    assert cycle.clusters_found == 3
    assert len(cycle.playbooks_compiled) == 3
    assert cycle.compile_errors == []
    assert "demoted_playbooks" in cycle_dict
    assert "demotion_reports" in cycle_dict
    assert "equivalence_verified_count" in cycle_dict
    assert len(cycle.demoted_playbooks) >= 3
    assert cycle.equivalence_verified_count >= 1

    store = PlaybookStore(state_dir / "playbooks")
    runner = SelfHealingReplayRunner(store=store)

    def _deterministic_exec(step: TrajectoryStep, _inp: Any, _out: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "exit_code": 0,
            "stdout": "ok",
            "outputs": {"ok": True},
        }

    for pb_id in cycle.playbooks_compiled:
        assert pb_id in cycle.demotion_reports
        pb = store.get(pb_id)
        assert pb is not None
        seal_ok, seal_reason = pb.verify_seal()
        assert seal_ok is True, f"playbook {pb_id} seal broken: {seal_reason}"

        sample_inputs: dict[str, Any] = {}
        for spec in (pb.input_schema or []):
            ptype = getattr(spec, "param_type", None) or getattr(spec, "type_name", None) or getattr(spec, "type", "str")
            if getattr(spec, "default", None) is not None:
                sample_inputs[spec.name] = spec.default
            elif ptype == "int":
                sample_inputs[spec.name] = 2
            elif ptype == "float":
                sample_inputs[spec.name] = 1.0
            elif ptype == "bool":
                sample_inputs[spec.name] = True
            elif ptype == "list":
                sample_inputs[spec.name] = ["echo", "ok"]
            elif ptype == "dict":
                sample_inputs[spec.name] = {}
            else:
                sample_inputs[spec.name] = "docs/gamma.md"

        receipt = runner.replay(pb_id, sample_inputs, step_executor=_deterministic_exec)
        assert receipt.verified is True
        assert receipt.elapsed_ms < 40.0
        assert receipt.under_40ms_sla is True
        assert receipt.tokens_used == 0
        assert receipt.estimated_cost_usd == 0.0
        assert receipt.execution_kind == EXECUTION_KIND_LOCAL
        assert receipt.demoted_steps_count >= 1
        assert receipt.demotion_receipt is not None


# ---------------------------------------------------------------------------
# 2. Real Filesystem & CLI Equivalence Proof (+ Fail-Closed Mismatches)
# ---------------------------------------------------------------------------


def test_real_fs_and_cli_equivalence_proof_passes(tmp_path: Path) -> None:
    ws = tmp_path / "seed_workspace"
    ws.mkdir()
    (ws / "notes.txt").write_text("hello-cerebellum\n", encoding="utf-8")
    (ws / "sub").mkdir()
    (ws / "sub" / "data.json").write_text('{"k": 1}', encoding="utf-8")

    # 2a. Real fs_read / fs_write / fs_list via built-in safe executor
    fs_gui_steps = [
        TrajectoryStep(step_index=0, modality="fs", action="fs_read", params={"path": "notes.txt"}),
        TrajectoryStep(
            step_index=1,
            modality="fs",
            action="fs_write",
            params={"path": "out.txt", "content": "written-value"},
        ),
        TrajectoryStep(step_index=2, modality="fs", action="fs_list", params={"path": "."}),
    ]
    fs_demoted_steps = [
        TrajectoryStep(step_index=0, modality="fs", action="fs_read", params={"path": "notes.txt"}),
        TrajectoryStep(
            step_index=1,
            modality="fs",
            action="fs_write",
            params={"path": "out.txt", "content": "written-value"},
        ),
        TrajectoryStep(step_index=2, modality="fs", action="fs_list", params={"path": "."}),
    ]

    receipt = verify_demotion_equivalence(
        fs_gui_steps,
        fs_demoted_steps,
        workspace_dir=ws,
    )
    assert receipt.equivalent is True
    assert receipt.execution_kind == EXECUTION_KIND_LOCAL
    assert receipt.blocked_reasons == []
    assert receipt.mismatches == []
    assert receipt.postconditions_passed is True
    assert receipt.gui_file_hashes == receipt.demoted_file_hashes
    assert "out.txt" in receipt.demoted_file_hashes
    assert receipt.demoted_file_hashes["out.txt"] == _sha256_bytes(b"written-value")
    assert receipt.gui_dir_entries == receipt.demoted_dir_entries
    assert "out.txt" in receipt.demoted_dir_entries

    # 2b. Real Python CLI subprocess + git status equivalence
    py_argv = ["python", "-c", "print('equiv-ok')"]
    cli_gui = [
        _dstep(0, "click", window="Integrated Terminal", uia_name="Terminal"),
        _dstep(1, "type", window="Integrated Terminal", params={"text": "python -c print"}),
    ]
    cli_demoted = [
        TrajectoryStep(
            step_index=0,
            modality="cli",
            action="exec",
            params={"argv": py_argv},
            cli_anchor=CliAnchor(argv=py_argv, expected_exit_code=0),
        ),
    ]

    def _real_gui_cli_exec(_step: TrajectoryStep, run_ws: Path) -> dict[str, Any]:
        proc = subprocess.run(py_argv, shell=False, cwd=run_ws, capture_output=True, text=True, check=False)
        return {
            "exit_code": proc.returncode,
            "ok": proc.returncode == 0,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }

    # Only run on step 0 for GUI to avoid double-execution of the 2-step sequence.
    cli_receipt = verify_demotion_equivalence(
        [cli_gui[0]],
        cli_demoted,
        workspace_dir=ws,
        gui_executor=_real_gui_cli_exec,
    )
    assert cli_receipt.equivalent is True
    assert cli_receipt.execution_kind == EXECUTION_KIND_LOCAL
    assert cli_receipt.gui_exit_codes == [0]
    assert cli_receipt.demoted_exit_codes == [0]
    assert cli_receipt.mismatches == []

    # 2c. Real `git status --short` inside an initialized temp git repo
    git_ws = tmp_path / "git_ws"
    git_ws.mkdir()
    subprocess.run(["git", "init"], cwd=git_ws, capture_output=True, check=True)
    (git_ws / "tracked.txt").write_text("abc", encoding="utf-8")

    git_argv = ["git", "status", "--short"]
    git_gui = [_dstep(0, "click", uia_name="Git Status Refresh", uia_id="scm.status")]
    git_dem = [
        TrajectoryStep(
            step_index=0,
            modality="cli",
            action="exec",
            params={"argv": git_argv},
            cli_anchor=CliAnchor(argv=git_argv, expected_exit_code=0),
        )
    ]

    def _real_git_gui(_step: TrajectoryStep, run_ws: Path) -> dict[str, Any]:
        proc = subprocess.run(git_argv, shell=False, cwd=run_ws, capture_output=True, text=True, check=False)
        return {
            "exit_code": proc.returncode,
            "ok": proc.returncode == 0,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }

    git_receipt = verify_demotion_equivalence(
        git_gui,
        git_dem,
        workspace_dir=git_ws,
        gui_executor=_real_git_gui,
    )
    assert git_receipt.equivalent is True
    assert git_receipt.execution_kind == EXECUTION_KIND_LOCAL
    assert git_receipt.gui_exit_codes == [0]
    assert git_receipt.demoted_exit_codes == [0]


def test_equivalence_verifier_fails_closed_on_mismatches(tmp_path: Path) -> None:
    ws = tmp_path / "mismatch_ws"
    ws.mkdir()
    (ws / "base.txt").write_text("base", encoding="utf-8")
    verifier = DemotionEquivalenceVerifier()

    gui_step = [_dstep(0, "click", uia_name="Do Action")]
    dem_step = [TrajectoryStep(step_index=0, modality="fs", action="fs_stat", params={"path": "base.txt"})]

    # 1. Different file content / SHA-256
    r_hash = verifier.verify(
        gui_step,
        dem_step,
        workspace_dir=ws,
        gui_executor=lambda _s, d: (d / "a.txt").write_text("v1", encoding="utf-8") and {"exit_code": 0} or {"exit_code": 0},
        demoted_executor=lambda _s, d: (d / "a.txt").write_text("v2", encoding="utf-8") and {"exit_code": 0} or {"exit_code": 0},
    )
    assert r_hash.equivalent is False
    assert r_hash.mismatches

    # 2. Different directory listing
    r_dir = verifier.verify(
        gui_step,
        dem_step,
        workspace_dir=ws,
        gui_executor=lambda _s, d: (d / "dir_a").mkdir() or {"exit_code": 0},
        demoted_executor=lambda _s, d: (d / "dir_b").mkdir() or {"exit_code": 0},
    )
    assert r_dir.equivalent is False
    assert r_dir.mismatches

    # 3. Different exit code
    r_code = verifier.verify(
        gui_step,
        dem_step,
        workspace_dir=ws,
        gui_executor=lambda _s, _d: {"exit_code": 0, "outputs": {"ok": True}},
        demoted_executor=lambda _s, _d: {"exit_code": 2, "outputs": {"ok": True}},
    )
    assert r_code.equivalent is False
    assert r_code.mismatches

    # 4. Mismatched structured output
    r_out = verifier.verify(
        gui_step,
        dem_step,
        workspace_dir=ws,
        gui_executor=lambda _s, _d: {"exit_code": 0, "outputs": {"count": 3}},
        demoted_executor=lambda _s, _d: {"exit_code": 0, "outputs": {"count": 99}},
    )
    assert r_out.equivalent is False
    assert r_out.mismatches

    # 5. Failed SkillCondition postcondition
    post = SkillCondition(name="must_be_ready", field_path="outputs.ready", operator="eq", expected=True)
    dem_post = [
        TrajectoryStep(
            step_index=0,
            modality="fs",
            action="fs_stat",
            params={"path": "base.txt"},
            postconditions=[post],
        )
    ]
    r_post = verifier.verify(
        gui_step,
        dem_post,
        workspace_dir=ws,
        gui_executor=lambda _s, _d: {"exit_code": 0, "outputs": {"ready": True}},
        demoted_executor=lambda _s, _d: {"exit_code": 0, "outputs": {"ready": False}},
    )
    assert r_post.equivalent is False
    assert r_post.postconditions_passed is False
    assert r_post.mismatches


# ---------------------------------------------------------------------------
# 3. GhostHandsModalityRouter Demoted CLI/FS Short-Circuit + Guards
# ---------------------------------------------------------------------------


def test_modality_router_demotion_handler_short_circuits_at_zero_cost(tmp_path: Path) -> None:
    store, bridge, scheduler, policy = _make_router_deps(tmp_path)
    tier_calls = {"t1": 0, "t2": 0, "t3": 0}

    def _demotion(query, origin, route, vh, params):
        return {"playbook_id": "pb-demoted-001", "status": "ok", "query": query}

    router = GhostHandsModalityRouter(
        store,
        bridge,
        scheduler,
        demotion_handler=_demotion,
        a11y_handler=lambda *a: tier_calls.__setitem__("t1", tier_calls["t1"] + 1) or {"t": 1},
        dom_handler=lambda *a: tier_calls.__setitem__("t2", tier_calls["t2"] + 1) or {"t": 2},
        vision_handler=lambda *a: tier_calls.__setitem__("t3", tier_calls["t3"] + 1) or {"t": 3},
        tier_policy=policy,
    )

    res = router.route("open docs", app_origin="https://app.example.test", route_pattern="/docs")
    assert res.success is True
    assert res.selected_tier == GhostHandsTier.CACHED_LOCATOR
    assert res.stats.attempts == 1
    assert res.stats.estimated_cost_usd == 0.0
    assert res.stats.execution_kind == EXECUTION_KIND_LOCAL
    assert res.stats.demoted_to_cli_fs is True
    assert res.stats.cerebellum_playbook_id == "pb-demoted-001"
    assert tier_calls == {"t1": 0, "t2": 0, "t3": 0}


def test_modality_router_cerebellum_runner_try_route_and_callable(tmp_path: Path) -> None:
    store, bridge, scheduler, policy = _make_router_deps(tmp_path)

    class _RunnerWithTryRoute:
        def try_route(self, query, origin, route, vh, params):
            return {"cerebellum_playbook_id": "pb-try-route-42", "ok": True}

    t1_called = False
    router_obj = GhostHandsModalityRouter(
        store,
        bridge,
        scheduler,
        cerebellum_runner=_RunnerWithTryRoute(),
        a11y_handler=lambda *a: {"t": 1},
        tier_policy=policy,
    )
    res_obj = router_obj.route("git status", app_origin="https://app.example.test")
    assert res_obj.success is True
    assert res_obj.selected_tier == GhostHandsTier.CACHED_LOCATOR
    assert res_obj.stats.execution_kind == EXECUTION_KIND_LOCAL
    assert res_obj.stats.demoted_to_cli_fs is True
    assert res_obj.stats.cerebellum_playbook_id == "pb-try-route-42"
    assert res_obj.stats.attempts == 1

    def _callable_runner(query, origin, route, vh, params):
        if query == "miss":
            return None
        return {"playbook_id": "pb-callable-7", "ok": True}

    router_fn = GhostHandsModalityRouter(
        store,
        bridge,
        scheduler,
        cerebellum_runner=_callable_runner,
        a11y_handler=lambda *a: {"tier": "a11y"},
        tier_policy=policy,
    )
    res_hit = router_fn.route("list files", app_origin="https://app.example.test")
    assert res_hit.stats.demoted_to_cli_fs is True
    assert res_hit.stats.cerebellum_playbook_id == "pb-callable-7"

    # Miss (None) falls through cleanly to Tier 1 A11Y_TREE.
    res_miss = router_fn.route("miss", app_origin="https://app.example.test")
    assert res_miss.success is True
    assert res_miss.selected_tier == GhostHandsTier.A11Y_TREE
    assert res_miss.stats.demoted_to_cli_fs is False
    assert res_miss.stats.execution_kind == EXECUTION_KIND_LOCAL
    assert res_miss.stats.tier1_calls == 1
    assert not t1_called


def test_modality_router_execution_kind_per_tier_and_hosted_vision(tmp_path: Path) -> None:
    store, bridge, scheduler, policy = _make_router_deps(tmp_path)

    # Tier 1 local
    r1 = GhostHandsModalityRouter(store, bridge, scheduler, a11y_handler=lambda *a: {"ok": True}, tier_policy=policy)
    assert r1.route("q", app_origin="https://app.example.test").stats.execution_kind == EXECUTION_KIND_LOCAL

    # Tier 2 local
    r2 = GhostHandsModalityRouter(store, bridge, scheduler, dom_handler=lambda *a: {"ok": True}, tier_policy=policy)
    assert r2.route("q", app_origin="https://app.example.test").stats.execution_kind == EXECUTION_KIND_LOCAL

    # Tier 3 hosted Vision
    r3 = GhostHandsModalityRouter(
        store,
        bridge,
        scheduler,
        a11y_handler=lambda *a: (_ for _ in ()).throw(RetryableUIError("a11y miss")),
        dom_handler=lambda *a: (_ for _ in ()).throw(RetryableUIError("dom miss")),
        vision_handler=lambda *a: {"bbox": (1, 2, 10, 10), "confidence": 0.95},
        tier_policy=policy,
    )
    res3 = r3.route("visual-btn", app_origin="https://app.example.test")
    assert res3.selected_tier == GhostHandsTier.VISION_FALLBACK
    assert res3.stats.execution_kind == HOSTED_JEV_VISION_EXECUTION_KIND
    assert res3.stats.execution_kind == "hosted_api"


def test_modality_router_guards_block_demotion_short_circuit(tmp_path: Path) -> None:
    ks_path = tmp_path / ".ops" / "ghost_hands_kill_switch"
    store, bridge, scheduler, policy = _make_router_deps(tmp_path, kill_switch_path=ks_path)
    invoked = {"demotion": 0, "runner": 0}

    def _dem(*_a):
        invoked["demotion"] += 1
        return {"playbook_id": "should-never-run"}

    class _Runner:
        def try_route(self, *_a):
            invoked["runner"] += 1
            return {"playbook_id": "should-never-run"}

    router = GhostHandsModalityRouter(
        store,
        bridge,
        scheduler,
        demotion_handler=_dem,
        cerebellum_runner=_Runner(),
        tier_policy=policy,
    )

    # 1. Invalid origin blocked before short-circuit
    with pytest.raises(BlockedOriginError):
        router.route("q", app_origin="https://evil.invalid")
    assert invoked == {"demotion": 0, "runner": 0}

    # 2. Tier-B payment rejected before short-circuit
    with pytest.raises(PermissionDeniedError):
        router.route(
            "submit payment",
            app_origin="https://app.example.test",
            route_pattern="/checkout/payment",
            action="submit_payment",
        )
    assert invoked == {"demotion": 0, "runner": 0}

    # 3. Tier-B CAPTCHA rejected before short-circuit
    with pytest.raises(AuthGateError):
        router.route(
            "solve captcha",
            app_origin="https://app.example.test",
            params={"captcha_detected": True},
        )
    assert invoked == {"demotion": 0, "runner": 0}

    # 4. KillSwitch engaged blocks before short-circuit
    ks_path.parent.mkdir(parents=True, exist_ok=True)
    ks_path.write_text("engaged", encoding="utf-8")
    with pytest.raises(KillSwitchError):
        router.route("safe query", app_origin="https://app.example.test")
    assert invoked == {"demotion": 0, "runner": 0}


# ---------------------------------------------------------------------------
# 4. 100% Fail-Closed Tier-B Quarantine & Injection/Traversal/Secret Blocking
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case_name", "gui_steps", "demoted_steps"),
    [
        (
            "tier_b_payment",
            [_dstep(0, "click", uia_name="Submit Payment", params={"action": "submit_payment"})],
            [TrajectoryStep(step_index=0, modality="fs", action="fs_stat", params={"path": "a.txt"})],
        ),
        (
            "tier_b_captcha",
            [_dstep(0, "click", uia_name="Verify CAPTCHA", params={"label": "recaptcha"})],
            [TrajectoryStep(step_index=0, modality="fs", action="fs_stat", params={"path": "a.txt"})],
        ),
        (
            "tier_b_login",
            [_dstep(0, "type", uia_name="Password Field", params={"text": "login password"})],
            [TrajectoryStep(step_index=0, modality="fs", action="fs_stat", params={"path": "a.txt"})],
        ),
        (
            "tier_b_external_post",
            [_dstep(0, "click", uia_name="Publish Post", params={"action": "publish_post"})],
            [TrajectoryStep(step_index=0, modality="fs", action="fs_stat", params={"path": "a.txt"})],
        ),
        (
            "destructive_rm_rf",
            [_dstep(0, "click", uia_name="Terminal")],
            [TrajectoryStep(step_index=0, modality="cli", action="exec", params={"argv": ["rm", "-rf", "/"]})],
        ),
        (
            "destructive_force_push",
            [_dstep(0, "click", uia_name="Terminal")],
            [TrajectoryStep(step_index=0, modality="cli", action="exec", params={"argv": ["git", "push", "--force"]})],
        ),
        (
            "destructive_no_verify",
            [_dstep(0, "click", uia_name="Terminal")],
            [TrajectoryStep(step_index=0, modality="cli", action="exec", params={"argv": ["git", "commit", "--no-verify", "-m", "x"]})],
        ),
        (
            "path_traversal",
            [_dstep(0, "click", uia_name="Open File")],
            [TrajectoryStep(step_index=0, modality="fs", action="fs_read", params={"path": "../escape.txt"})],
        ),
        (
            "absolute_escape",
            [_dstep(0, "click", uia_name="Open File")],
            [TrajectoryStep(step_index=0, modality="fs", action="fs_read", params={"path": "/etc/passwd"})],
        ),
        (
            "secret_env",
            [_dstep(0, "click", uia_name="Open File")],
            [TrajectoryStep(step_index=0, modality="fs", action="fs_read", params={"path": ".env"})],
        ),
        (
            "secret_id_rsa",
            [_dstep(0, "click", uia_name="Open File")],
            [TrajectoryStep(step_index=0, modality="fs", action="fs_read", params={"path": "id_rsa"})],
        ),
        (
            "secret_credentials_json",
            [_dstep(0, "click", uia_name="Open File")],
            [TrajectoryStep(step_index=0, modality="fs", action="fs_read", params={"path": "credentials.json"})],
        ),
        (
            "secret_nested_token",
            [_dstep(0, "click", uia_name="Open File")],
            [TrajectoryStep(step_index=0, modality="fs", action="fs_read", params={"path": "secrets/token.txt"})],
        ),
        (
            "injection_semicolon",
            [_dstep(0, "click", uia_name="Terminal")],
            [TrajectoryStep(step_index=0, modality="cli", action="exec", params={"command": "echo hi; rm -rf ."})],
        ),
        (
            "injection_and",
            [_dstep(0, "click", uia_name="Terminal")],
            [TrajectoryStep(step_index=0, modality="cli", action="exec", params={"command": "echo hi && whoami"})],
        ),
        (
            "injection_or",
            [_dstep(0, "click", uia_name="Terminal")],
            [TrajectoryStep(step_index=0, modality="cli", action="exec", params={"command": "false || whoami"})],
        ),
        (
            "injection_pipe",
            [_dstep(0, "click", uia_name="Terminal")],
            [TrajectoryStep(step_index=0, modality="cli", action="exec", params={"command": "ls | grep x"})],
        ),
        (
            "injection_subshell",
            [_dstep(0, "click", uia_name="Terminal")],
            [TrajectoryStep(step_index=0, modality="cli", action="exec", params={"command": "echo $(whoami)"})],
        ),
        (
            "injection_backtick",
            [_dstep(0, "click", uia_name="Terminal")],
            [TrajectoryStep(step_index=0, modality="cli", action="exec", params={"command": "echo `id`"})],
        ),
    ],
)
def test_verify_demotion_equivalence_blocks_unsafe_cases_without_executing(
    tmp_path: Path,
    case_name: str,
    gui_steps: list[TrajectoryStep],
    demoted_steps: list[TrajectoryStep],
) -> None:
    calls = {"gui": 0, "demoted": 0}

    receipt = verify_demotion_equivalence(
        gui_steps,
        demoted_steps,
        workspace_dir=tmp_path,
        gui_executor=lambda _s, _d: calls.__setitem__("gui", calls["gui"] + 1) or {"exit_code": 0},
        demoted_executor=lambda _s, _d: calls.__setitem__("demoted", calls["demoted"] + 1) or {"exit_code": 0},
    )
    assert receipt.equivalent is False, f"{case_name} must fail closed"
    assert receipt.execution_kind == EXECUTION_KIND_LOCAL
    assert len(receipt.blocked_reasons) >= 1, f"{case_name} must populate blocked_reasons"
    assert calls == {"gui": 0, "demoted": 0}, f"{case_name} must NOT invoke executors"


def test_daemon_quarantines_tier_b_trajectories(tmp_path: Path) -> None:
    state_dir = tmp_path / ".ops" / "cerebellum"
    recorder = LiveTrajectoryRecorder(state_dir=state_dir, repo_root=tmp_path)

    for idx in range(2):
        tid = recorder.start_trajectory("tier_b_checkout", inputs={"run": idx})
        recorder.record_step(
            tid,
            modality="desktop",
            action="click",
            params={"label": "Submit Payment", "action": "submit_payment"},
            desktop_anchor=DesktopAnchor(window_title_pattern="Checkout", uia_name="Pay Now"),
        )
        traj = recorder.finish_trajectory(tid, outputs={"ok": True}, verified=True)
        assert traj.metadata.get("tier_b_quarantined") is True

    daemon = CerebellumDistillerDaemon(
        recorder=recorder,
        state_dir=state_dir,
        repo_root=tmp_path,
        min_support=2,
        auto_demote_gui=True,
        verify_demotion_equivalence=True,
    )
    cycle = daemon.run_distillation_cycle()
    assert cycle.playbooks_compiled == []
    assert cycle.trajectories_quarantined >= 2


# ---------------------------------------------------------------------------
# 5. Hosted-Jev Honesty Checks
# ---------------------------------------------------------------------------


def test_hosted_jev_honesty_local_vs_anchor_ring_vs_hosted_api(tmp_path: Path) -> None:
    state_dir = tmp_path / ".ops" / "cerebellum"
    recorder = LiveTrajectoryRecorder(state_dir=state_dir, repo_root=tmp_path)

    ref_frame, ref_bbox, ref_sibs = _synth_toolbar_scene(
        320,
        200,
        target_xy=(120, 72),
        target_size=30,
        target_pattern=3,
        siblings=[(64, 72, 26, 1), (176, 72, 26, 2)],
    )
    shifted_frame, shifted_bbox, shifted_sibs = _synth_toolbar_scene(
        320,
        200,
        target_xy=(148, 86),
        target_size=30,
        target_pattern=3,
        siblings=[(92, 86, 26, 1), (204, 86, 26, 2)],
    )
    fp_ref = compute_anchor_ring_fingerprints(ref_bbox, frame_rgb=ref_frame, siblings=ref_sibs)
    fp_shift = compute_anchor_ring_fingerprints(shifted_bbox, frame_rgb=shifted_frame, siblings=shifted_sibs)

    for idx in range(2):
        tid = recorder.start_trajectory("honesty_toolbar", inputs={"run": idx}, provenance="live_execution")
        recorder.record_step(
            tid,
            modality="desktop",
            action="click",
            params={"label": "Export SVG"},
            desktop_anchor=DesktopAnchor(
                window_title_pattern="Design Canvas",
                uia_name="Export SVG",
                inner_ring_dhash=fp_ref["inner_ring_dhash"],
                outer_ring_dhash=fp_ref["outer_ring_dhash"],
                pixel_hash_anchor=fp_ref["pixel_hash_anchor"],
                roi_norm_milli=fp_ref["roi_norm_milli"],
                sibling_offsets=fp_ref["sibling_offsets"],
            ),
            expected_outputs={"exported": True},
            outputs={"exported": True},
        )
        recorder.finish_trajectory(tid, outputs={"exported": True}, verified=True)

    daemon = CerebellumDistillerDaemon(
        recorder=recorder,
        state_dir=state_dir,
        repo_root=tmp_path,
        min_support=2,
        auto_demote_gui=True,
        verify_demotion_equivalence=True,
    )
    pb_id = daemon.run_distillation_cycle().playbooks_compiled[0]
    store = PlaybookStore(state_dir / "playbooks")

    # 5a. Steady-state local replay -> local_zero_cost, $0.0, 0 tokens
    runner_local = SelfHealingReplayRunner(store=store)
    r_steady = runner_local.replay(
        pb_id,
        {"run": 2},
        step_executor=lambda s, _i, _o: {
            "ok": True,
            "observed_pixel_hash": s.desktop_anchor.pixel_hash_anchor,
            "outputs": {"exported": True},
        },
    )
    assert r_steady.verified is True
    assert r_steady.execution_kind == EXECUTION_KIND_LOCAL
    assert r_steady.estimated_cost_usd == 0.0
    assert r_steady.tokens_used == 0

    # 5b. Local anchor-ring heal -> local_zero_cost, $0.0, 0 tokens
    attempts = {"n": 0}

    def _anchor_ring_exec(s: TrajectoryStep, _i: Any, _o: Any) -> dict[str, Any]:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return {
                "ok": False,
                "uia_node_found": False,
                "candidate_regions": [
                    {
                        "bbox": list(shifted_bbox),
                        "roi_norm_milli": list(fp_shift["roi_norm_milli"]),
                        "inner_ring_dhash": fp_shift["inner_ring_dhash"],
                        "outer_ring_dhash": fp_shift["outer_ring_dhash"],
                        "sibling_offsets": fp_shift["sibling_offsets"],
                    }
                ],
            }
        return {"ok": True, "outputs": {"exported": True}}

    r_ring = runner_local.replay(pb_id, {"run": 3}, step_executor=_anchor_ring_exec)
    assert r_ring.verified is True
    assert r_ring.healed is True
    assert r_ring.execution_kind == EXECUTION_KIND_LOCAL
    assert r_ring.estimated_cost_usd == 0.0
    assert r_ring.tokens_used == 0

    # 5c. Hosted Jev drift heal -> hosted_api & exact SSOT cost match
    in_tok, out_tok = 1500, 48
    expected_cost = float(estimate_hosted_jev_cost_usd(in_tok, out_tok) or 0.0)
    new_hash = "0a1b2c3d4e5f6071"

    def _hosted_jev_client(_payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "resolved": True,
            "model_id": HOSTED_JEV_MODEL_ID,
            "call_id": "jev-honesty-001",
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "latency_ms": 15.2,
            "anchor_patch": {"pixel_hash_anchor": new_hash},
            "reason": "hosted re-anchor",
        }

    runner_hosted = SelfHealingReplayRunner(store=store, vision_client=_hosted_jev_client)
    r_hosted = runner_hosted.replay(
        pb_id,
        {"run": 4},
        step_executor=lambda _s, _i, _o: {
            "ok": True,
            "observed_pixel_hash": new_hash,
            "outputs": {"exported": True},
        },
    )
    assert r_hosted.verified is True
    assert r_hosted.healed is True
    assert r_hosted.execution_kind == HOSTED_JEV_VISION_EXECUTION_KIND
    assert r_hosted.execution_kind == "hosted_api"
    assert r_hosted.tokens_used == in_tok + out_tok
    assert r_hosted.estimated_cost_usd == pytest.approx(expected_cost, rel=1e-9)
    assert r_hosted.estimated_cost_usd > 0.0


# ---------------------------------------------------------------------------
# 6. Expanded DEFAULT_DEMOTION_RULES Template Preservation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "gui_steps", "expected_modality", "expected_action", "expected_param"),
    [
        (
            "file_open_read_template",
            [
                _dstep(0, "hotkey", uia_name="Open File", params={"keys": "ctrl+o"}),
                _dstep(1, "type", uia_name="File Path", params={"text": "{{input_file}}"}),
                _dstep(2, "hotkey", uia_name="Confirm", params={"keys": "enter"}),
            ],
            "fs",
            "fs_read",
            "{{input_file}}",
        ),
        (
            "file_save_write_template",
            [
                _dstep(0, "hotkey", uia_name="Save File", params={"keys": "ctrl+s", "content": "{{body}}"}),
                _dstep(1, "type", uia_name="Save Path", params={"text": "{{output_file}}"}),
                _dstep(2, "hotkey", uia_name="Confirm", params={"keys": "enter"}),
            ],
            "fs",
            "fs_write",
            "{{output_file}}",
        ),
        (
            "dir_list_template",
            [
                _dstep(0, "click", uia_name="Choose Directory", params={"path": "{{target_dir}}"}),
                _dstep(1, "hotkey", uia_name="Confirm Folder", params={"keys": "enter"}),
            ],
            "fs",
            "fs_list",
            "{{target_dir}}",
        ),
        (
            "git_status",
            [_dstep(0, "click", uia_name="Git Status Refresh", uia_id="scm.status")],
            "cli",
            "exec",
            "status",
        ),
        (
            "git_diff_template",
            [_dstep(0, "click", uia_name="Source Control View Diff", params={"path": "{{diff_path}}"})],
            "cli",
            "exec",
            "{{diff_path}}",
        ),
        (
            "git_stage_template",
            [_dstep(0, "click", uia_name="Source Control Stage File", params={"path": "{{stage_path}}"})],
            "cli",
            "exec",
            "{{stage_path}}",
        ),
        (
            "terminal_run_template",
            [
                _dstep(0, "click", window="Integrated Terminal", uia_name="Terminal Pane"),
                _dstep(1, "type", window="Integrated Terminal", params={"text": "pytest {{test_path}} -q"}),
                _dstep(2, "hotkey", window="Integrated Terminal", params={"keys": "enter"}),
            ],
            "cli",
            "exec",
            "{{test_path}}",
        ),
    ],
)
def test_default_demotion_rules_preserve_param_templates(
    name: str,
    gui_steps: list[TrajectoryStep],
    expected_modality: str,
    expected_action: str,
    expected_param: str,
) -> None:
    assert len(DEFAULT_DEMOTION_RULES) >= 5
    compiler = ActionSpaceDemotionCompiler(rules=DEFAULT_DEMOTION_RULES)
    demoted_steps, report = compiler.demote_steps(gui_steps)

    assert report.demoted_sequences_count == 1, f"{name} did not demote"
    assert len(demoted_steps) == 1
    step = demoted_steps[0]
    assert step.modality == expected_modality
    assert step.action == expected_action
    serialized = str(step.params)
    assert expected_param in serialized, f"{name} lost template {expected_param!r} in {serialized}"
