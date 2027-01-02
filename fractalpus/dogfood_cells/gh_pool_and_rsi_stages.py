"""Stage 6 (Ghost Hands Session Pool) & RSI Empirical Fail-Closed Checks.

Extracted from ``fractalpus.self_host_dogfood`` (SING-33C).
Zero imports from ``fractalpus.self_host_dogfood``.
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path

from fractalpus.ghost_hands_pool import (
    BACKEND_HEADLESS_BROWSER_CDP,
    BACKEND_LOCAL_DESKTOP_EXCLUSIVE,
    BACKEND_VIRTUAL_DISPLAY_CONTAINER,
    ExclusiveLeaseContentionError,
    FencingViolationError,
    GhostHandsSessionPool,
    HeadlessBrowserCdpDriver,
    LocalDesktopExclusiveDriver,
    VirtualDisplayContainerDriver,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    COGNITIVE_TRACE_FILENAME,
)
from fractalpus.vitals.dogfood_receipt_evaluator import (
    EngineStageReceipt,
    EvidenceClass,
)


def _run_stage_gh_pool(ops_dir: Path, live_mode: bool) -> EngineStageReceipt:
    t0 = time.perf_counter()
    gh_dir = ops_dir / "ghost_hands"
    gh_dir.mkdir(parents=True, exist_ok=True)
    preexisting_sentinel = gh_dir / "kill_switch_sentinel"
    telemetry_path = gh_dir / "ghost_hands_pool_telemetry.jsonl"
    lock_path = gh_dir / "host_desktop.lock"
    preexisting_kill_switch_present = preexisting_sentinel.exists()

    isolation_checks_passed = 0
    fencing_check_passed = False
    exclusive_contention_passed = False
    kill_switch_revoked_count = 0
    kill_switch_active_after_trip = False
    workers_leased = 0
    simulated_actions = 0

    with tempfile.TemporaryDirectory(prefix="dogfood_ks_", dir=str(gh_dir)) as ks_tmp:
        kill_switch_path = Path(ks_tmp) / "kill_switch_sentinel"
        pool = GhostHandsSessionPool(
            drivers=[
                HeadlessBrowserCdpDriver(max_concurrency=4, allow_simulated=True),
                VirtualDisplayContainerDriver(max_concurrency=4, allow_simulated=True),
                LocalDesktopExclusiveDriver(max_concurrency=1, allow_simulated=True),
            ],
            kill_switch_path=kill_switch_path,
            telemetry_path=telemetry_path,
            default_ttl_sec=15.0,
            host_desktop_lock_path=lock_path,
            allow_simulated=True,
        )
        try:
            lease_cdp = pool.acquire("agent_cdp_1", preferred_backend=BACKEND_HEADLESS_BROWSER_CDP)
            lease_vdisp = pool.acquire("agent_vdisp_1", preferred_backend=BACKEND_VIRTUAL_DISPLAY_CONTAINER)
            workers_leased += 2

            if lease_cdp.display_endpoint != lease_vdisp.display_endpoint:
                isolation_checks_passed += 1

            act_cdp = pool.execute_action(lease_cdp.session_id, lease_cdp.fencing_token, "noop_probe", {"target": "local_sandbox"})
            act_vdisp = pool.execute_action(lease_vdisp.session_id, lease_vdisp.fencing_token, "noop_probe", {"target": "local_sandbox"})
            if act_cdp.isolation_verified and act_vdisp.isolation_verified:
                isolation_checks_passed += 1
            simulated_actions = int(act_cdp.simulated) + int(act_vdisp.simulated)

            # Verify fencing rejects stale/invalid token
            try:
                pool.execute_action(lease_cdp.session_id, lease_cdp.fencing_token + 999, "noop_probe")
            except FencingViolationError:
                fencing_check_passed = True

            # Verify exclusive lock contention on local_desktop_exclusive
            lease_excl = pool.acquire("agent_excl_1", preferred_backend=BACKEND_LOCAL_DESKTOP_EXCLUSIVE)
            workers_leased += 1
            try:
                pool.acquire("agent_excl_2", preferred_backend=BACKEND_LOCAL_DESKTOP_EXCLUSIVE, wait_timeout_sec=0.0)
            except ExclusiveLeaseContentionError:
                exclusive_contention_passed = True
            pool.release(lease_excl.session_id, lease_excl.fencing_token)

            # Verify kill-switch revokes remaining active leases
            kill_switch_revoked_count = pool.trigger_kill_switch(reason="self_host_dogfood_smoke")
            kill_switch_active_after_trip = pool.is_kill_switch_active()
            status_snap = pool.status()
        finally:
            pool.close()

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ok = (
        isolation_checks_passed == 2
        and fencing_check_passed
        and exclusive_contention_passed
        and kill_switch_revoked_count >= 2
        and kill_switch_active_after_trip
    )
    return EngineStageReceipt(
        engine_id="gh_pool_host_verification",
        stage_name="Authorized Ghost Hands Session Pool Host Verification",
        status="ok" if ok else "degraded",
        unit_verified=bool(ok),
        live_verified=False,
        latency_ms=elapsed_ms,
        metrics={
            "workers_leased": workers_leased,
            "isolation_checks_passed": isolation_checks_passed,
            "fencing_check_passed": fencing_check_passed,
            "exclusive_contention_passed": exclusive_contention_passed,
            "kill_switch_revoked_count": kill_switch_revoked_count,
            "kill_switch_active_after_trip": kill_switch_active_after_trip,
            "preexisting_kill_switch_present": preexisting_kill_switch_present,
            "peak_concurrency": status_snap.get("peak_concurrency", 0),
            "simulated_actions": simulated_actions,
            "driver_mode": "isolated_control_plane_simulated",
        },
        artifacts=[str(telemetry_path)],
        measured_benefit={
            "isolation_checks_passed": isolation_checks_passed,
            "revoked_leases_on_kill_switch": kill_switch_revoked_count,
        },
        modeled_benefit={
            "is_modeled": True,
            "assumptions": "Control-plane smoke only; zero physical OS mouse/keyboard input or anti-bot activity.",
            "estimated_cursor_collisions_prevented": 1 if exclusive_contention_passed else 0,
        },
        evidence_class="mock_only",
        synthetic_smoke_ok=bool(ok),
        provenance_summary=(
            "driver_mode='isolated_control_plane_simulated'; "
            "no physical OS input or live browser host receipt."
        ),
    )


def _run_stage_rsi_empirical_checks(
    repo_path: Path,
    ops_path: Path,
    live_mode: bool,
) -> EngineStageReceipt:
    t0 = time.perf_counter()

    # 1. TelemetryMiner check (never fabricates records; reports parse_errors).
    miner_ok = False
    parse_errors = 0
    records_mined = 0
    miner_error: str | None = None
    try:
        from fractalpus.rsi.telemetry_miner import TelemetryMiner

        miner = TelemetryMiner(repo_root=repo_path)
        run_dirs = [ops_path] if ops_path.is_dir() else []
        bundle = miner.mine_run_dirs(run_dirs)
        miner_ok = True
        parse_errors = int(getattr(bundle, "parse_errors", 0))
        records_mined = len(bundle.records)
    except Exception as exc:  # noqa: BLE001 - report telemetry miner error in stage receipt
        miner_error = f"{exc.__class__.__name__}: {exc}"

    # 2. AdaptiveAnomalyDetector warmup fail-closed check.
    warmup_fail_closed_ok = False
    detector_error: str | None = None
    try:
        from fractalpus.rsi.anomaly_and_synthesis import AdaptiveAnomalyDetector

        detector = AdaptiveAnomalyDetector(warmup_min_samples=5, min_count_floor=1)
        warmup_events = [
            detector.observe("dogfood_warmup_probe", timestamp=1000.0 + i)
            for i in range(4)
        ]
        warmup_fail_closed_ok = all(ev is None for ev in warmup_events)
    except Exception as exc:  # noqa: BLE001 - report anomaly detector error in stage receipt
        detector_error = f"{exc.__class__.__name__}: {exc}"

    # 3. PolicyMutator AST validation + empirical DR-OPE fail-closed check.
    ast_validation_ok = False
    baseline_ast_ok = False
    forbidden_import_rejected = False
    dr_ope_fail_closed_ok = False
    policy_error: str | None = None
    try:
        from fractalpus.rsi.policy_mutator import (
            PolicyMutator,
            PolicySurface,
            replay_policy_on_trace,
            validate_policy_ast,
        )

        mutator = PolicyMutator()
        baselines = mutator.default_baselines()
        watch_prog = baselines[PolicySurface.WATCH_BACKOFF]
        baseline_ast_ok, _, _ = validate_policy_ast(
            watch_prog.source_code,
            watch_prog.function_name,
        )
        bad_ast_ok, _, _ = validate_policy_ast(
            "import os\ndef watch_backoff_seconds(s, r, c):\n    return 1.0\n",
            "watch_backoff_seconds",
        )
        forbidden_import_rejected = not bad_ast_ok
        ast_validation_ok = bool(baseline_ast_ok and forbidden_import_rejected)

        replay_res = replay_policy_on_trace(
            watch_prog,
            {"stall_seconds": 30.0, "retry_count": 1, "compactions": 0},
        )
        dr_ope_fail_closed_ok = getattr(replay_res, "empirical_available", None) is False
    except Exception as exc:  # noqa: BLE001 - report policy mutator error in stage receipt
        policy_error = f"{exc.__class__.__name__}: {exc}"

    # 4. immutable_rails negative control (honestly report unchecked if unavailable).
    immutable_rails_checked = False
    immutable_rails_blocked_ok = False
    try:
        from fractalpus.rsi import immutable_rails

        immutable_rails_checked = True
        try:
            immutable_rails.check_path_immutable("hooks/guard_universal_safety.py")
        except immutable_rails.ImmutableRailViolation:
            immutable_rails_blocked_ok = True
    except ImportError:
        immutable_rails_checked = False
        immutable_rails_blocked_ok = False

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ok = bool(
        miner_ok
        and warmup_fail_closed_ok
        and ast_validation_ok
        and dr_ope_fail_closed_ok
        and (not immutable_rails_checked or immutable_rails_blocked_ok)
    )
    has_live_telemetry = bool(
        live_mode
        and (
            (ops_path / COGNITIVE_TRACE_FILENAME).is_file()
            or records_mined > 0
        )
    )
    evidence_class: EvidenceClass = (
        "live_local_os_or_fs" if has_live_telemetry else "synthetic_smoke"
    )
    live_verified = bool(ok and evidence_class == "live_local_os_or_fs")

    errors = [e for e in (miner_error, detector_error, policy_error) if e]
    return EngineStageReceipt(
        engine_id="rsi_empirical_checks",
        stage_name="RSI Empirical Fail-Closed Checks",
        status="ok" if ok else "degraded",
        unit_verified=ok,
        live_verified=live_verified,
        latency_ms=elapsed_ms,
        metrics={
            "miner_ok": miner_ok,
            "parse_errors": parse_errors,
            "records_mined": records_mined,
            "warmup_fail_closed_ok": warmup_fail_closed_ok,
            "baseline_ast_ok": baseline_ast_ok,
            "forbidden_import_rejected": forbidden_import_rejected,
            "ast_validation_ok": ast_validation_ok,
            "dr_ope_fail_closed_ok": dr_ope_fail_closed_ok,
            "immutable_rails_checked": immutable_rails_checked,
            "immutable_rails_blocked_ok": immutable_rails_blocked_ok,
        },
        measured_benefit={
            "miner_ok": int(miner_ok),
            "parse_errors": parse_errors,
            "records_mined": records_mined,
            "warmup_fail_closed_ok": int(warmup_fail_closed_ok),
            "ast_validation_ok": int(ast_validation_ok),
            "dr_ope_fail_closed_ok": int(dr_ope_fail_closed_ok),
            "immutable_rails_checked": int(immutable_rails_checked),
            "immutable_rails_blocked_ok": int(immutable_rails_blocked_ok),
        },
        modeled_benefit={
            "is_modeled": False,
            "assumptions": "Direct empirical RSI fail-closed checks; zero modeled uplift.",
            "estimated_tokens_saved": 0,
        },
        error="; ".join(errors) if errors else None,
        evidence_class=evidence_class,
        synthetic_smoke_ok=ok,
        provenance_summary=(
            f"live_mode={live_mode}; records_mined={records_mined}; parse_errors={parse_errors}; "
            f"warmup_fail_closed_ok={warmup_fail_closed_ok}; ast_validation_ok={ast_validation_ok}; "
            f"dr_ope_fail_closed_ok={dr_ope_fail_closed_ok}; "
            f"immutable_rails_checked={immutable_rails_checked}; "
            f"immutable_rails_blocked_ok={immutable_rails_blocked_ok}."
        ),
    )
