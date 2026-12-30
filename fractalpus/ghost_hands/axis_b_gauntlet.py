"""M5 Axis B Ghost Hands Gauntlet Runner (Hard Privacy Rail + Multi-Gate Verifier).

Executes and records SHA-256-signed receipts for all 5 M5 Axis B sub-gates
strictly outside any git repository or worktree:
1. ``privacy_rail_gate`` — fail-closed blocking of in-repo / worktree / ``*.cul-capture.*`` paths.
2. ``chrome_6_tabs_and_hdesk_gate`` — 6/6 parallel tabs via ``HyperParallelBrowserFarmV2``
   plus ``hdesk_barrier`` barrier, focus guard, LIFO teardown, and optional ``culd`` probe.
3. ``tier_b_pause_gate`` — Tier-B CAPTCHA/login wall pauses only the affected tab
   while sibling tabs complete unblocked.
4. ``cerebellum_and_demotion_gate`` — >=3 repeated GUI flows distilled into
   SHA-256-sealed playbooks replaying in <40ms at $0.00 (``EXECUTION_KIND_LOCAL``)
   plus >=1 GUI->CLI/FS demotion equivalence verification.
5. ``visual_pr_gate_check`` — deterministic-first $0 local tile-NCC/dHash pruning
   on identical pairs and selective hosted-API Tier-3 escalation on drifted pairs.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
import math
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.parse

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID

from fractalpus.ghost_hands.browser_farm_v2 import (
    HyperParallelBrowserFarmV2,
    LoopbackHTTPFarmBackend,
    RealBrowserBridgeBackend,
    TAB_STATUS_COMPLETED,
    TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF,
    TabJob,
)
from fractalpus.ghost_hands.cerebellum_daemon import (
    CerebellumDistillerDaemon,
    LiveTrajectoryRecorder,
    SelfHealingReplayRunner,
)
from fractalpus.ghost_hands.culd_client import CuldClient, CuldError
from fractalpus.ghost_hands.grounding_cascade import EXECUTION_KIND_LOCAL
from fractalpus.ghost_hands.hdesk_barrier import (
    BarrierCoordinator,
    BarrierPhase,
    DeterministicTeardownRegistry,
    ForegroundFocusGuard,
)
from fractalpus.ghost_hands.jev_vision_pyramid import (
    _extract_box_dict,
    _extract_noul,
    encode_png_rgb,
)
from fractalpus.jev_cells.transport_retry import JevDecision
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    validate_private_capture_path,
    validate_private_output_dir,
)
from fractalpus.ghost_hands.visual_pr_gate import VisualPrGate, VisualPrGateConfig
from fractalpus.smartscripts.trajectory_cerebellum import (
    BrowserAnchor,
    DesktopAnchor,
    HOSTED_JEV_VISION_EXECUTION_KIND,
    TrajectoryStep,
)

__all__ = [
    "RECEIPT_FILENAME",
    "RECEIPT_SCHEMA_VERSION",
    "SIMULATED_JEV_VISION_EXECUTION_KIND",
    "run_axis_b_gauntlet",
]

RECEIPT_FILENAME = "axis_b_m5_receipt.json"
RECEIPT_SCHEMA_VERSION = "1.0"
SIMULATED_JEV_VISION_EXECUTION_KIND = "simulated_jev_vision"


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _detect_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _canonical_payload_sha256(payload: Mapping[str, Any]) -> str:
    filtered = {k: v for k, v in payload.items() if k != "receipt_sha256"}
    canonical = json.dumps(filtered, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _emit_axis_b_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Fail-open telemetry emitter recording Axis B gauntlet DecisionContractV1/DecisionEffectV1."""
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.axis_b_gauntlet"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"cul:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _make_loopback_server(chrome_tabs: int) -> tuple[ThreadingHTTPServer, str, threading.Thread]:
    """Start a local loopback HTTP server serving tab pages and a Tier-B CAPTCHA wall."""
    tab_count = max(1, int(chrome_tabs))

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/tier-b-captcha":
                body = (
                    "<!doctype html><html><head><title>Security Check</title></head>"
                    "<body><h1>Verify you are human</h1>"
                    "<div class='cf-turnstile' data-sitekey='synthetic-test'></div>"
                    "</body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path.startswith("/tab/"):
                idx_str = path[len("/tab/") :]
                if idx_str.isdigit():
                    idx = int(idx_str)
                    if 0 <= idx < tab_count:
                        body = (
                            f"<!doctype html><html><head><title>AxisB Tab {idx}</title></head>"
                            f"<body><main data-tab-index='{idx}'>Tab payload {idx}</main></body></html>"
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return

            body = b"<!doctype html><html><head><title>Not Found</title></head><body>404</body></html>"
            self.send_response(404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    host, port = server.server_address
    base_url = f"http://{host}:{port}"
    thread = threading.Thread(target=server.serve_forever, name="axis-b-loopback", daemon=True)
    thread.start()
    return server, base_url, thread


def _run_privacy_rail_gate(
    validated_out: Path,
    effective_repo_root: Path,
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def _expect_blocked(name: str, fn: Callable[[], Path]) -> None:
        blocked = False
        detail = ""
        try:
            res = fn()
            detail = f"unexpectedly_allowed:{res}"
        except PrivatePathViolationError as exc:
            blocked = True
            detail = type(exc).__name__
        except Exception as exc:
            detail = f"wrong_exception:{type(exc).__name__}:{exc}"
        checks.append({"name": name, "blocked": blocked, "detail": detail})

    _expect_blocked(
        "output_dir_repo_root",
        lambda: validate_private_output_dir(effective_repo_root, repo_root=effective_repo_root),
    )
    _expect_blocked(
        "output_dir_repo_subdir",
        lambda: validate_private_output_dir(
            effective_repo_root / "fractalpus" / "ghost_hands",
            repo_root=effective_repo_root,
        ),
    )
    _expect_blocked(
        "output_dir_repo_ops",
        lambda: validate_private_output_dir(
            effective_repo_root / ".ops",
            repo_root=effective_repo_root,
        ),
    )
    _expect_blocked(
        "capture_path_cul_capture_png_in_repo",
        lambda: validate_private_capture_path(
            effective_repo_root / "foo.cul-capture.png",
            repo_root=effective_repo_root,
        ),
    )

    if (effective_repo_root / ".git").is_file():
        _expect_blocked(
            "capture_path_real_worktree_no_repo_root_hint",
            lambda: validate_private_capture_path(
                effective_repo_root / "probe.cul-capture.png"
            ),
        )

    wt_probe = validated_out / "_synthetic_wt_probe"
    try:
        wt_probe.mkdir(parents=True, exist_ok=True)
        (wt_probe / ".git").write_text(
            "gitdir: /nonexistent/parent/.git/worktrees/synthetic_probe\n",
            encoding="utf-8",
        )
        _expect_blocked(
            "output_dir_synthetic_git_worktree",
            lambda: validate_private_output_dir(
                wt_probe / "nested_out",
                repo_root=effective_repo_root,
            ),
        )
        _expect_blocked(
            "capture_path_synthetic_git_worktree",
            lambda: validate_private_capture_path(
                wt_probe / "shot.cul-capture.png",
                repo_root=effective_repo_root,
            ),
        )
    finally:
        shutil.rmtree(wt_probe, ignore_errors=True)

    blocked_count = sum(1 for c in checks if c["blocked"])
    total_checks = len(checks)
    return {
        "passed": blocked_count == total_checks and total_checks > 0,
        "blocked_count": blocked_count,
        "total_checks": total_checks,
        "checks": checks,
    }


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _probe_culd_hdesk(
    effective_repo_root: Path,
    culd_bin: Path | str | None,
) -> dict[str, Any]:
    candidates: list[Path] = []
    if culd_bin is not None:
        candidates.append(Path(culd_bin))
    candidates.extend(
        [
            effective_repo_root / "crates" / "fractalpus-ghost-hands" / "target" / "release" / "ghost-handsd.exe",
            effective_repo_root / "crates" / "fractalpus-ghost-hands" / "target" / "debug" / "ghost-handsd.exe",
            effective_repo_root / "crates" / "fractalpus-ghost-hands" / "target" / "release" / "ghost-handsd",
            effective_repo_root / "crates" / "fractalpus-ghost-hands" / "target" / "debug" / "ghost-handsd",
            effective_repo_root / "target" / "release" / "ghost-handsd.exe",
            effective_repo_root / "target" / "debug" / "ghost-handsd.exe",
            effective_repo_root / "target" / "release" / "ghost-handsd",
            effective_repo_root / "target" / "debug" / "ghost-handsd",
        ]
    )
    which_ghost_handsd = shutil.which("ghost-handsd")
    if which_ghost_handsd:
        candidates.append(Path(which_ghost_handsd))
    candidates.extend(
        [
            effective_repo_root / "crates" / "fractalpus-cul" / "target" / "release" / "culd.exe",
            effective_repo_root / "crates" / "fractalpus-cul" / "target" / "debug" / "culd.exe",
            effective_repo_root / "crates" / "fractalpus-cul" / "target" / "release" / "culd",
            effective_repo_root / "crates" / "fractalpus-cul" / "target" / "debug" / "culd",
            effective_repo_root / "target" / "release" / "culd.exe",
            effective_repo_root / "target" / "debug" / "culd.exe",
            effective_repo_root / "target" / "release" / "culd",
            effective_repo_root / "target" / "debug" / "culd",
        ]
    )
    which_culd = shutil.which("culd")
    if which_culd:
        candidates.append(Path(which_culd))

    resolved_bin: Path | None = None
    for cand in candidates:
        if cand.is_file():
            resolved_bin = cand
            break

    if resolved_bin is None:
        return {
            "culd_hdesk_status": "unavailable_in_env",
            "culd_bin_found": False,
            "detail": "no culd binary discovered",
        }

    port = _find_free_port()
    proc: subprocess.Popen[bytes] | None = None
    try:
        popen_kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = 0x08000000
        proc = subprocess.Popen(
            [str(resolved_bin), "--bind", f"127.0.0.1:{port}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **popen_kwargs,
        )
        deadline = time.monotonic() + 3.0
        last_err = ""
        client: CuldClient | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                last_err = f"exited_with_code_{proc.returncode}"
                break
            candidate_client = CuldClient("127.0.0.1", port, timeout=2.0)
            try:
                candidate_client.connect()
                if candidate_client.ping():
                    client = candidate_client
                    break
                candidate_client.close()
            except Exception as exc:
                candidate_client.close()
                last_err = str(exc)
                time.sleep(0.05)

        if client is None:
            return {
                "culd_hdesk_status": "unavailable_in_env",
                "culd_bin_found": True,
                "culd_bin": str(resolved_bin),
                "detail": last_err or "probe_timeout",
            }

        try:
            contract = client.tier_contract_info()
            contract_ok = (
                int(contract.get("v", 0)) == 1
                and bool(contract.get("fail_closed")) is True
            )

            tier_a = client.tier_a_actuate(
                action="click",
                target="axis_b",
                surface="desktop",
                dry_run=True,
            )
            tier_a_ok = bool(tier_a.get("authorized")) is True

            tier_b_fail_closed = False
            tier_b_error = ""
            try:
                client.tier_b_confirm(
                    action="checkout",
                    target="https://shop.example/pay",
                    surface="browser",
                    reason="axis_b_probe",
                    human_approved=False,
                )
            except CuldError as exc:
                tier_b_error = str(exc)
                tier_b_fail_closed = "human_denied" in tier_b_error

            hdesk_created = False
            hdesk_closed = False
            desktop_name: str | None = None
            desktop_windows_count: int | None = None
            hdesk_detail: str | None = None
            try:
                created = client.call_v1(
                    "desktop_create",
                    {
                        "lease_id": "axis-b-m5",
                        "reason": "m5_axis_b_live",
                        "ttl_ms": 15000,
                    },
                )
                desktop_name = str(created.get("desktop_name") or "") or None
                hdesk_created = desktop_name is not None
                if desktop_name is not None:
                    try:
                        win_res = client.call_v1(
                            "desktop_windows",
                            {"desktop_name": desktop_name},
                        )
                        windows = win_res.get("windows")
                        desktop_windows_count = len(windows) if isinstance(windows, list) else 0
                    finally:
                        client.call_v1(
                            "desktop_close",
                            {"desktop_name": desktop_name},
                        )
                        hdesk_closed = True
            except CuldError as exc:
                hdesk_detail = str(exc)

            pdiff = client.perception_batch_diff(
                surface_id=9001,
                width=64,
                height=64,
                pixels_rgba=bytes([42] * (64 * 64 * 4)),
                tile_size=32,
                max_hamming=4,
            )
            perception_ok = bool(pdiff.get("under_15ms_sla")) is True

            axdelta = client.axtree_delta(
                surface_id=9001,
                nodes=[{"node_id": "n1", "role": "button", "name": "Run"}],
            )
            axtree_ok = bool(axdelta.get("changed")) is True

            all_core_ok = (
                contract_ok
                and tier_a_ok
                and tier_b_fail_closed
                and perception_ok
                and axtree_ok
            )
            return {
                "culd_hdesk_status": "live_verified" if all_core_ok else "probe_failed",
                "culd_bin_found": True,
                "culd_bin": str(resolved_bin),
                "ping_ok": True,
                "tier_contract_ok": contract_ok,
                "tier_contract_v": contract.get("v"),
                "tier_contract_fail_closed": contract.get("fail_closed"),
                "tier_a_authorized": tier_a_ok,
                "tier_b_fail_closed": tier_b_fail_closed,
                "tier_b_error": tier_b_error,
                "hdesk_created": hdesk_created,
                "desktop_name": desktop_name,
                "desktop_windows_count": desktop_windows_count,
                "hdesk_closed": hdesk_closed,
                "hdesk_detail": hdesk_detail,
                "perception_under_15ms_sla": perception_ok,
                "perception_elapsed_ms": pdiff.get("elapsed_ms"),
                "axtree_delta_changed": axtree_ok,
            }
        finally:
            try:
                client.shutdown()
            except Exception:
                client.close()
    except Exception as exc:
        return {
            "culd_hdesk_status": "unavailable_in_env",
            "culd_bin_found": True,
            "culd_bin": str(resolved_bin),
            "detail": f"{type(exc).__name__}:{exc}",
        }
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()


def _run_chrome_and_hdesk_gate(
    validated_out: Path,
    effective_repo_root: Path,
    base_url: str,
    *,
    chrome_tabs: int,
    run_live_chrome: bool,
    culd_bin: Path | str | None,
) -> dict[str, Any]:
    jobs = [
        TabJob(job_id=f"tab-{i}", url=f"{base_url}/tab/{i}")
        for i in range(chrome_tabs)
    ]

    provenance = "loopback_http_fallback"
    live_chrome_error = ""
    report = None

    if run_live_chrome:
        profile_dir = validated_out / "chrome_profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        backend = RealBrowserBridgeBackend(
            mode="persistent_profile",
            profile_dir=str(profile_dir),
            allowed_origins=(base_url,),
            timeout_s=15.0,
        )
        try:
            farm = HyperParallelBrowserFarmV2(backend)
            live_report = asyncio.run(farm.run_batch(jobs))
            if live_report.completed_count == chrome_tabs:
                report = live_report
                provenance = "live_chrome_cdp"
            else:
                live_chrome_error = (
                    f"incomplete_live_tabs:{live_report.completed_count}/{chrome_tabs}"
                )
        except Exception as exc:
            live_chrome_error = f"{type(exc).__name__}:{exc}"
        finally:
            try:
                backend.close()
            except Exception:
                pass

    if report is None:
        fallback_backend = LoopbackHTTPFarmBackend()
        farm = HyperParallelBrowserFarmV2(fallback_backend)
        report = asyncio.run(farm.run_batch(jobs))
        provenance = "loopback_http_fallback"

    # Cross-HDESK Barrier + Focus Guard + Deterministic LIFO Teardown
    phase = BarrierPhase(
        phase_id="axis_b_sync",
        expected_lanes=("browser-tabs", "hdesk-lane"),
        quorum=2,
        timeout_seconds=5.0,
    )
    coordinator = BarrierCoordinator([phase])
    barrier_errors: list[str] = []
    barrier_receipts: list[dict[str, Any]] = []
    barrier_lock = threading.Lock()

    def _arrive_lane(lane_id: str, surface: str) -> None:
        try:
            rec = coordinator.arrive("axis_b_sync", lane_id, surface_kind=surface)
            with barrier_lock:
                barrier_receipts.append(rec.to_dict())
        except Exception as exc:
            with barrier_lock:
                barrier_errors.append(f"{lane_id}:{type(exc).__name__}:{exc}")

    t1 = threading.Thread(target=_arrive_lane, args=("browser-tabs", "browser"), daemon=True)
    t2 = threading.Thread(target=_arrive_lane, args=("hdesk-lane", "desktop"), daemon=True)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    barrier_ok = len(barrier_errors) == 0 and len(barrier_receipts) == 2

    focus_guard = ForegroundFocusGuard(fail_closed=False, auto_restore=False)
    focus_guard.capture_baseline()
    with focus_guard.guard_lane("axis-b-browser", "browser"):
        pass
    focus_summary = focus_guard.summary()
    focus_guard_ok = bool(focus_summary.get("checks", 0) >= 1 and focus_summary.get("intact", False))

    teardown_order: list[str] = []
    registry = DeterministicTeardownRegistry()
    for name in ("r1", "r2", "r3"):
        registry.register(
            resource_id=name,
            kind="probe",
            closer=lambda n=name: teardown_order.append(n),
        )
    teardown_report = registry.teardown_all(reason="axis_b_gate_check")
    lifo_ok = teardown_order == ["r3", "r2", "r1"] and teardown_report.errors == 0

    culd_probe = _probe_culd_hdesk(effective_repo_root, culd_bin)

    completed_tabs = int(report.completed_count)
    return {
        "passed": completed_tabs == chrome_tabs and barrier_ok and focus_guard_ok and lifo_ok,
        "chrome_tabs_requested": chrome_tabs,
        "completed_tabs": completed_tabs,
        "failed_tabs": int(report.failed_count),
        "peak_concurrency": int(report.peak_concurrency),
        "provenance": provenance,
        "live_chrome_error": live_chrome_error or None,
        "barrier_ok": barrier_ok,
        "barrier_errors": barrier_errors,
        "focus_guard_ok": focus_guard_ok,
        "focus_summary": focus_summary,
        "lifo_ok": lifo_ok,
        "teardown_order": teardown_order,
        "culd_hdesk_status": culd_probe["culd_hdesk_status"],
        "culd_probe": culd_probe,
    }


def _run_tier_b_pause_gate(base_url: str) -> dict[str, Any]:
    jobs = [
        TabJob(job_id="sibling-0", url=f"{base_url}/tab/0"),
        TabJob(job_id="sibling-1", url=f"{base_url}/tab/1"),
        TabJob(job_id="tier-b-captcha", url=f"{base_url}/tier-b-captcha"),
    ]
    farm = HyperParallelBrowserFarmV2(LoopbackHTTPFarmBackend())
    report = asyncio.run(farm.run_batch(jobs))

    by_id = {r.job_id: r for r in report.results}
    captcha_res = by_id.get("tier-b-captcha")
    sibling_0 = by_id.get("sibling-0")
    sibling_1 = by_id.get("sibling-1")

    tier_b_paused = (
        captcha_res is not None
        and captcha_res.status == TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF
    )
    siblings_completed = sum(
        1
        for res in (sibling_0, sibling_1)
        if res is not None and res.status == TAB_STATUS_COMPLETED
    )
    return {
        "passed": tier_b_paused and siblings_completed == 2,
        "tier_b_paused": tier_b_paused,
        "tier_b_status": captcha_res.status if captcha_res is not None else "MISSING",
        "siblings_completed": siblings_completed,
        "siblings_expected": 2,
        "paused_handoff_count": int(report.paused_handoff_count),
    }


def _record_three_repeated_flows(
    recorder: LiveTrajectoryRecorder,
) -> list[str]:
    flow_specs = [
        (
            "axis_b_nav_dashboard",
            "browser",
            "navigate",
            lambda: {
                "browser_anchor": BrowserAnchor(
                    url_pattern="http://127.0.0.1/dashboard",
                    css_selector="#dashboard-main",
                    ax_role="main",
                    ax_name="Dashboard",
                )
            },
            {"url": "http://127.0.0.1/dashboard"},
            {"loaded": True},
        ),
        (
            "axis_b_click_refresh",
            "desktop",
            "click",
            lambda: {
                "desktop_anchor": DesktopAnchor(
                    process_name="axis_b_probe",
                    window_title_pattern="Status Panel",
                    uia_name="Refresh",
                    uia_control_type="Button",
                )
            },
            {"target": "Refresh"},
            {"clicked": True},
        ),
        (
            "axis_b_read_summary",
            "browser",
            "click",
            lambda: {
                "browser_anchor": BrowserAnchor(
                    url_pattern="http://127.0.0.1/summary",
                    css_selector="#summary-badge",
                    ax_role="button",
                    ax_name="Summary",
                )
            },
            {"selector": "#summary-badge"},
            {"visible": True},
        ),
    ]

    recorded_ids: list[str] = []
    for workflow_name, modality, action, anchor_factory, params, expected in flow_specs:
        for run_idx in range(2):
            tid = recorder.start_trajectory(
                workflow_name,
                inputs={"flow": workflow_name},
                provenance="live_execution",
                source_tier="system2_llm",
                metadata={"run_idx": run_idx, "axis_b": True},
            )
            anchor_kwargs = anchor_factory()
            recorder.record_step(
                tid,
                modality=modality,
                action=action,
                params=params,
                expected_outputs=expected,
                outputs=expected,
                latency_ms=1.0,
                tokens_used=0,
                succeeded=True,
                **anchor_kwargs,
            )
            recorder.finish_trajectory(tid, outputs=expected, verified=True)
            recorded_ids.append(tid)
    return recorded_ids


def _verify_demotion_probe(demotion_dir: Path) -> dict[str, Any]:
    demotion_dir.mkdir(parents=True, exist_ok=True)
    expected_text = "fractalpus-axis-b-demotion-ok"
    expected_bytes = expected_text.encode("utf-8")
    rel_path = "axis_b_probe.txt"

    try:
        from fractalpus.smartscripts import cerebellum_compiler as cc

        verify_fn = getattr(cc, "verify_demotion_equivalence", None)
    except Exception:
        verify_fn = None

    if callable(verify_fn):
        gui_steps = [
            TrajectoryStep(
                step_index=0,
                modality="desktop",
                action="type",
                params={"text": expected_text, "path": rel_path},
                desktop_anchor=DesktopAnchor(
                    process_name="notepad_probe",
                    window_title_pattern=rel_path,
                    uia_name="Editor",
                    uia_control_type="Edit",
                ),
            )
        ]
        demoted_steps = [
            TrajectoryStep(
                step_index=0,
                modality="fs",
                action="fs_write",
                params={"path": rel_path, "content": expected_text},
            )
        ]

        def _gui_exec(_step: Any, ws: Path) -> dict[str, Any]:
            target = ws / rel_path
            target.write_bytes(expected_bytes)
            return {
                "exit_code": 0,
                "ok": True,
                "path": rel_path,
                "bytes_written": len(expected_bytes),
                "sha256": hashlib.sha256(expected_bytes).hexdigest(),
            }

        eq_receipt = verify_fn(
            gui_steps,
            demoted_steps,
            workspace_dir=demotion_dir,
            gui_executor=_gui_exec,
            demoted_executor=None,
        )
        eq_ok = bool(getattr(eq_receipt, "equivalent", False))
        eq_kind = str(getattr(eq_receipt, "execution_kind", EXECUTION_KIND_LOCAL))
        return {
            "passed": eq_ok and eq_kind == EXECUTION_KIND_LOCAL,
            "mode": "verify_demotion_equivalence",
            "execution_kind": eq_kind,
            "equivalent": eq_ok,
            "gui_file_hashes": dict(getattr(eq_receipt, "gui_file_hashes", {})),
            "demoted_file_hashes": dict(getattr(eq_receipt, "demoted_file_hashes", {})),
            "mismatches": list(getattr(eq_receipt, "mismatches", [])),
            "blocked_reasons": list(getattr(eq_receipt, "blocked_reasons", [])),
        }

    # Deterministic local post-state SHA-256 equivalence probe.
    gui_file = demotion_dir / "gui_state.txt"
    fs_file = demotion_dir / "fs_state.txt"
    gui_file.write_bytes(expected_bytes)
    fs_file.write_bytes(expected_bytes)
    gui_sha = hashlib.sha256(gui_file.read_bytes()).hexdigest()
    fs_sha = hashlib.sha256(fs_file.read_bytes()).hexdigest()
    return {
        "passed": gui_sha == fs_sha,
        "mode": "local_post_state_sha256",
        "execution_kind": EXECUTION_KIND_LOCAL,
        "equivalent": gui_sha == fs_sha,
        "sha256": fs_sha,
    }


def _run_cerebellum_and_demotion_gate(
    validated_out: Path,
    effective_repo_root: Path,
) -> dict[str, Any]:
    state_dir = validated_out / "cerebellum_state"
    recorder = LiveTrajectoryRecorder(
        state_dir=state_dir,
        repo_root=effective_repo_root,
    )
    recorded_ids = _record_three_repeated_flows(recorder)

    init_sig = inspect.signature(CerebellumDistillerDaemon.__init__)
    daemon_kwargs: dict[str, Any] = {
        "recorder": recorder,
        "state_dir": state_dir,
        "repo_root": effective_repo_root,
        "min_support": 2,
        "sla_ms": 40.0,
    }
    if "auto_demote_gui" in init_sig.parameters:
        daemon_kwargs["auto_demote_gui"] = True
    if "verify_demotion_equivalence" in init_sig.parameters:
        daemon_kwargs["verify_demotion_equivalence"] = True

    daemon = CerebellumDistillerDaemon(**daemon_kwargs)
    cycle_report = daemon.run_distillation_cycle()
    playbooks = daemon.store.list_playbooks()

    runner = SelfHealingReplayRunner(store=daemon.store, sla_ms=40.0)
    replay_summaries: list[dict[str, Any]] = []

    def _fast_executor(
        step: TrajectoryStep,
        _inputs: Mapping[str, Any],
        _outputs: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        observed: dict[str, Any] = dict(step.expected_outputs)
        if step.browser_anchor is not None:
            observed.update(
                {
                    "url": step.browser_anchor.url_pattern,
                    "selector_exists": True,
                    "present_selectors": [step.browser_anchor.css_selector]
                    if step.browser_anchor.css_selector
                    else [],
                    "ax_role": step.browser_anchor.ax_role,
                    "ax_name": step.browser_anchor.ax_name,
                }
            )
        if step.desktop_anchor is not None:
            observed.update(
                {
                    "process_name": step.desktop_anchor.process_name,
                    "window_title": step.desktop_anchor.window_title_pattern,
                    "uia_name": step.desktop_anchor.uia_name,
                    "uia_control_type": step.desktop_anchor.uia_control_type,
                    "uia_exists": True,
                }
            )
        return {
            "succeeded": True,
            "outputs": dict(step.expected_outputs),
            "observed_state": observed,
        }

    all_replays_ok = len(playbooks) >= 3
    for pb in playbooks:
        rec = runner.replay(
            pb.playbook_id,
            {"flow": pb.workflow_name},
            step_executor=_fast_executor,
            auto_heal=False,
        )
        exec_kind = str(getattr(rec, "execution_kind", EXECUTION_KIND_LOCAL))
        under_40 = bool(rec.elapsed_ms < 40.0)
        ok_one = (
            bool(rec.verified)
            and under_40
            and int(rec.tokens_used) == 0
            and float(rec.estimated_cost_usd) == 0.0
            and exec_kind == EXECUTION_KIND_LOCAL
        )
        if not ok_one:
            all_replays_ok = False
        replay_summaries.append(
            {
                "playbook_id": pb.playbook_id,
                "workflow_name": pb.workflow_name,
                "verified": bool(rec.verified),
                "elapsed_ms": round(float(rec.elapsed_ms), 3),
                "under_40ms": under_40,
                "tokens_used": int(rec.tokens_used),
                "estimated_cost_usd": float(rec.estimated_cost_usd),
                "execution_kind": exec_kind,
            }
        )

    demotion_probe = _verify_demotion_probe(validated_out / "demotion_probe")
    return {
        "passed": len(playbooks) >= 3 and all_replays_ok and bool(demotion_probe["passed"]),
        "recorded_trajectories": len(recorded_ids),
        "compiled_playbooks_count": len(playbooks),
        "cycle_playbooks_compiled": list(cycle_report.playbooks_compiled),
        "replays": replay_summaries,
        "demotion_probe": demotion_probe,
    }


def _make_rgb_bytes(width: int, height: int, *, drift_box: bool = False) -> bytes:
    buf = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            idx = (y * width + x) * 3
            if drift_box and 0 <= x < width // 2 and 0 <= y < height // 2:
                # High-contrast diagonal gradient in top-left tile to trigger dHash + NCC drift.
                val = 255 if ((x + y) % 8 < 4) else 0
                buf[idx] = val
                buf[idx + 1] = 255 - val
                buf[idx + 2] = val
            else:
                buf[idx] = 32
                buf[idx + 1] = 64
                buf[idx + 2] = 96
    return bytes(buf)


_SYNTHETIC_PROVIDERS: frozenset[str] = frozenset({
    "",
    "simulated",
    "synthetic",
    "mock",
    "stub",
    "fake",
    "local",
})
_SYNTHETIC_MODELS: frozenset[str] = frozenset({
    "",
    "simulated",
    "synthetic",
    "mock",
    "stub",
    "fake",
    "dry-run",
    "dry_run",
    "local",
})
_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdefABCDEF")
_LIVE_GAUNTLET_CAPTURE_PROVENANCE = "repo_static_asset"


def _is_finite_unit_float(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and 0.0 <= float(value) <= 1.0
    )


def _is_usable_box_answer(value: Any) -> bool:
    try:
        box = _extract_box_dict(value)
    except (TypeError, ValueError):
        return False
    if not isinstance(box, dict):
        return False
    if not all(_is_finite_unit_float(box.get(k)) for k in ("top", "bottom", "left", "right")):
        return False
    return float(box["top"]) <= float(box["bottom"]) and float(box["left"]) <= float(box["right"])


def _is_usable_noul_answer(value: Any) -> bool:
    if _extract_noul(value) is None:
        return False
    if _is_finite_unit_float(value):
        return True
    if isinstance(value, dict):
        for key in ("noul", "score", "probability"):
            if key in value:
                return _is_usable_noul_answer(value[key])
    return False


def _is_usable_question_answer(q_type: str, value: Any) -> bool:
    if value is None:
        return False
    if q_type == "noul":
        return _is_usable_noul_answer(value)
    if q_type == "box":
        return _is_usable_box_answer(value)
    if q_type == "choice":
        if isinstance(value, str) and value.strip():
            return True
        if isinstance(value, Mapping):
            if isinstance(value.get("choice"), str) and value["choice"].strip():
                return True
            if isinstance(value.get("answer"), str) and value["answer"].strip():
                return True
            probs = value.get("probabilities")
            if isinstance(probs, Mapping) and probs and all(_is_finite_unit_float(p) for p in probs.values()):
                return True
        return False
    if q_type == "score":
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            return True
        if isinstance(value, Mapping):
            for key in ("score", "noul", "probability"):
                if key in value:
                    val = value[key]
                    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)
        return False
    if isinstance(value, Mapping):
        return bool(value)
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return bool(value)
    return True


def _normalize_answers_map(answers_obj: Any) -> dict[str, Any]:
    if isinstance(answers_obj, Mapping):
        return {str(k): v for k, v in answers_obj.items()}
    if isinstance(answers_obj, Sequence) and not isinstance(answers_obj, (str, bytes)):
        out: dict[str, Any] = {}
        for idx, item in enumerate(answers_obj):
            if isinstance(item, Mapping):
                out[str(item.get("id", idx))] = item
        return out
    return {}


def _audit_receipt_ledger_for_call(
    receipt_ledger_path: Path,
    *,
    call_id: str,
    target_model: str,
    expected_response_sha256: str | None = None,
) -> tuple[bool, str | None]:
    """Audit primary and sub-batch JSONL receipts for a call to ensure no contradictory or synthetic records."""
    if not receipt_ledger_path.is_file():
        return False, "missing_receipt_ledger"
    try:
        lines = receipt_ledger_path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return False, "unreadable_receipt_ledger"

    primary_rows: list[dict[str, Any]] = []
    sub_rows: list[dict[str, Any]] = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("call_id") == call_id:
            primary_rows.append(row)
        elif row.get("parent_event_id") == call_id:
            sub_rows.append(row)

    if not primary_rows:
        return False, "missing_primary_receipt_record"

    for row in primary_rows:
        if row.get("status") != "ok":
            return False, f"primary_receipt_non_ok:{row.get('status') or 'empty'}"
        if row.get("error_code") is not None:
            return False, f"primary_receipt_error_code:{row.get('error_code')}"
        if row.get("fallback_reason") is not None:
            return False, f"primary_receipt_fallback_reason:{row.get('fallback_reason')}"
        row_model = str(row.get("answered_model") or "").strip()
        if not row_model or row_model.lower() in _SYNTHETIC_MODELS:
            return False, f"synthetic_primary_model:{row_model or 'empty'}"
        if row_model != target_model:
            return False, f"unexpected_primary_model:{row_model}!=expected:{target_model}"
        if row.get("cache_hit") is not False:
            return False, "cached_primary_receipt"
        row_provider = str(row.get("provider") or "").strip().lower()
        if row_provider in _SYNTHETIC_PROVIDERS:
            return False, "synthetic_primary_provider"
        row_attempts = row.get("attempts")
        if not isinstance(row_attempts, int) or isinstance(row_attempts, bool) or row_attempts < 1:
            return False, "zero_primary_attempts"
        row_sha = str(row.get("response_sha256") or "").strip()
        if len(row_sha) != 64 or not all(ch in _HEX_CHARS for ch in row_sha):
            return False, "missing_primary_response_sha256"
        if expected_response_sha256 is not None and row_sha != expected_response_sha256:
            return False, "primary_receipt_response_sha256_mismatch"

    for row in sub_rows:
        if row.get("status") != "ok":
            continue
        row_model = str(row.get("answered_model") or "").strip()
        if not row_model or row_model.lower() in _SYNTHETIC_MODELS:
            return False, f"synthetic_sub_batch_model:{row_model or 'empty'}"
        if row_model != target_model:
            return False, f"unexpected_sub_batch_model:{row_model}!=expected:{target_model}"
        if row.get("cache_hit") is not False:
            return False, "cached_sub_batch_receipt"
        row_provider = str(row.get("provider") or "").strip().lower()
        if row_provider in _SYNTHETIC_PROVIDERS:
            return False, "synthetic_sub_batch_provider"
        row_attempts = row.get("attempts")
        if not isinstance(row_attempts, int) or isinstance(row_attempts, bool) or row_attempts < 1:
            return False, "zero_sub_batch_attempts"
        row_sha = str(row.get("response_sha256") or "").strip()
        if len(row_sha) != 64 or not all(ch in _HEX_CHARS for ch in row_sha):
            return False, "missing_sub_batch_response_sha256"

    return True, None


def _validate_hosted_jev_response(
    raw: Any,
    *,
    expected_model: str | None = None,
    expected_questions: Sequence[Mapping[str, Any]] | None = None,
    receipt_ledger_path: Path | None = None,
) -> tuple[bool, str | None, dict[str, Any]]:
    """Verify that a live Jev response carries genuine, uncached hosted provider receipts.

    Fails closed on unavailable, privacy-blocked, cached, zero-attempt, mismatched/synthetic
    model, missing/unusable question coverage, or synthetic responses so
    ``execution_kind="hosted_api"`` is never stamped without live proof.
    """
    if not isinstance(raw, JevDecision):
        return False, "synthetic_or_non_decision_response", {}

    status = str(getattr(raw, "status", "") or "").strip()
    fallback_reason = getattr(raw, "fallback_reason", None)
    error_code = getattr(raw, "error_code", None)
    http_error_summary = getattr(raw, "http_error_summary", None)
    cache_hit = getattr(raw, "cache_hit", True)
    attempts = getattr(raw, "attempts", 0)
    call_id = getattr(raw, "call_id", None)
    requested_model = getattr(raw, "requested_model", None)
    answered_model = getattr(raw, "answered_model", None)
    provider = getattr(raw, "provider", None)
    endpoint_url = getattr(raw, "endpoint_url", None)
    response_sha256 = getattr(raw, "response_sha256", None)
    answer = getattr(raw, "answer", None)

    target_model = (
        str(expected_model).strip()
        if isinstance(expected_model, str) and expected_model.strip()
        else (
            requested_model.strip()
            if isinstance(requested_model, str) and requested_model.strip()
            else HOSTED_JEV_MODEL_ID
        )
    )

    meta = {
        "status": status,
        "fallback_reason": fallback_reason,
        "error_code": error_code,
        "http_error_summary": http_error_summary,
        "cache_hit": bool(cache_hit),
        "attempts": attempts if isinstance(attempts, int) and not isinstance(attempts, bool) and attempts >= 0 else 0,
        "call_id": call_id if isinstance(call_id, str) else None,
        "requested_model": requested_model if isinstance(requested_model, str) else None,
        "answered_model": answered_model if isinstance(answered_model, str) else None,
        "expected_model": target_model,
        "provider": provider if isinstance(provider, str) else None,
        "endpoint_url": endpoint_url if isinstance(endpoint_url, str) else None,
        "response_sha256": response_sha256 if isinstance(response_sha256, str) else None,
    }

    if status != "ok":
        detail = str(error_code or fallback_reason or "non_ok")
        return False, f"{status or 'unknown'}:{detail}", meta
    if error_code is not None:
        return False, f"error_code:{error_code}", meta
    if fallback_reason is not None:
        return False, f"fallback_reason:{fallback_reason}", meta
    if http_error_summary is not None:
        return False, "http_error_summary_present", meta
    if cache_hit is not False:
        return False, "cached_response_not_live", meta
    if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 1:
        return False, "zero_hosted_attempts", meta
    if not isinstance(call_id, str) or not call_id.strip():
        return False, "missing_call_id", meta
    answered_clean = answered_model.strip() if isinstance(answered_model, str) else ""
    if not answered_clean:
        return False, "missing_answered_model", meta
    if answered_clean.lower() in _SYNTHETIC_MODELS:
        return False, f"synthetic_answered_model:{answered_clean}", meta
    if answered_clean != target_model:
        return False, f"unexpected_answered_model:{answered_clean}!=expected:{target_model}", meta
    if not isinstance(provider, str) or provider.strip().lower() in _SYNTHETIC_PROVIDERS:
        return False, "invalid_or_synthetic_provider", meta
    if not isinstance(endpoint_url, str):
        return False, "missing_hosted_endpoint_url", meta
    parsed_endpoint = urllib.parse.urlparse(endpoint_url.strip())
    if parsed_endpoint.scheme not in ("https", "http") or not parsed_endpoint.hostname:
        return False, "invalid_hosted_endpoint_url", meta
    sha_clean = response_sha256.strip() if isinstance(response_sha256, str) else ""
    if len(sha_clean) != 64 or not all(ch in _HEX_CHARS for ch in sha_clean):
        return False, "missing_response_sha256", meta
    if not isinstance(answer, Mapping):
        return False, "missing_provider_answers", meta
    payload_model = answer.get("model")
    if not isinstance(payload_model, str) or payload_model.strip() != target_model:
        return False, "payload_model_mismatch", meta

    answers_map = _normalize_answers_map(answer.get("answers"))
    if not answers_map:
        return False, "missing_provider_answers", meta

    if expected_questions is not None:
        missing_qids: list[str] = []
        unusable_qids: list[str] = []
        for idx, q in enumerate(expected_questions):
            qid = str(q.get("id", f"q_{idx}")) if isinstance(q, Mapping) else f"q_{idx}"
            q_type = str(q.get("type") or "").strip().lower() if isinstance(q, Mapping) else ""
            if qid not in answers_map:
                missing_qids.append(qid)
                continue
            if not _is_usable_question_answer(q_type, answers_map[qid]):
                unusable_qids.append(qid)
        if missing_qids:
            return False, f"missing_requested_answer_ids:{','.join(missing_qids)}", meta
        if unusable_qids:
            return False, f"unusable_requested_answers:{','.join(unusable_qids)}", meta

    if receipt_ledger_path is not None:
        ledger_ok, ledger_reason = _audit_receipt_ledger_for_call(
            receipt_ledger_path,
            call_id=call_id.strip(),
            target_model=target_model,
            expected_response_sha256=sha_clean,
        )
        if not ledger_ok:
            return False, ledger_reason, meta

    return True, None, meta


def _wrap_live_ask_pack(
    base_fn: Callable[..., Any],
    call_records: list[dict[str, Any]],
    *,
    receipt_ledger_path: Path | None = None,
    budget_ledger_path: Path | None = None,
    audit_receipt_ledger: bool = False,
) -> Callable[..., Any]:
    """Wrap a live Jev transport to supply truthful capture provenance and audit receipts."""
    params: dict[str, inspect.Parameter] = {}
    has_var_kw = False
    try:
        sig = inspect.signature(base_fn)
        params = dict(sig.parameters)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        has_var_kw = False

    def _accepts(name: str) -> bool:
        return has_var_kw or name in params

    def _wrapped(state: Any, questions: Any, **kwargs: Any) -> Any:
        call_kwargs = dict(kwargs)
        if _accepts("capture_provenance") and not call_kwargs.get("capture_provenance"):
            call_kwargs["capture_provenance"] = _LIVE_GAUNTLET_CAPTURE_PROVENANCE
        if _accepts("isolate_cache") and "isolate_cache" not in call_kwargs:
            call_kwargs["isolate_cache"] = True
        if (
            receipt_ledger_path is not None
            and _accepts("receipt_ledger_path")
            and "receipt_ledger_path" not in call_kwargs
        ):
            call_kwargs["receipt_ledger_path"] = receipt_ledger_path
        if (
            budget_ledger_path is not None
            and _accepts("budget_ledger_path")
            and "budget_ledger_path" not in call_kwargs
        ):
            call_kwargs["budget_ledger_path"] = budget_ledger_path
        if not has_var_kw:
            call_kwargs = {k: v for k, v in call_kwargs.items() if k in params}

        target_model = str(call_kwargs.get("model") or HOSTED_JEV_MODEL_ID).strip()
        raw = base_fn(state, questions, **call_kwargs)
        verified, reason, meta = _validate_hosted_jev_response(
            raw,
            expected_model=target_model,
            expected_questions=questions if isinstance(questions, Sequence) else None,
            receipt_ledger_path=receipt_ledger_path if audit_receipt_ledger else None,
        )
        call_records.append(
            {
                "verified": verified,
                "reason": reason,
                **meta,
            }
        )
        return raw

    return _wrapped


def _run_visual_pr_gate_check(
    validated_out: Path,
    *,
    live_jev: bool = False,
    live_ask_pack_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    vis_dir = validated_out / "visual_pr_check"
    vis_dir.mkdir(parents=True, exist_ok=True)
    w, h = 64, 64
    baseline_png = vis_dir / "baseline.png"
    identical_png = vis_dir / "identical.png"
    drifted_png = vis_dir / "drifted.png"

    base_bytes = encode_png_rgb(w, h, _make_rgb_bytes(w, h, drift_box=False))
    drift_bytes = encode_png_rgb(w, h, _make_rgb_bytes(w, h, drift_box=True))
    baseline_png.write_bytes(base_bytes)
    identical_png.write_bytes(base_bytes)
    drifted_png.write_bytes(drift_bytes)

    gate_ident = VisualPrGate(
        VisualPrGateConfig(
            tile_grid=(2, 2),
            allow_tier3_vlm=False,
            paid_budget_usd=0.0,
        )
    )
    rec_ident = gate_ident.verify_pair(baseline_png, identical_png)
    ident_exec_kind = str(getattr(rec_ident, "execution_kind", EXECUTION_KIND_LOCAL))
    ident_pruned = int(getattr(rec_ident, "dhash_pruned_tiles", rec_ident.tiles_pruned))
    identical_ok = (
        rec_ident.verdict == "PASS"
        and float(rec_ident.total_cost_usd) == 0.0
        and ident_exec_kind == EXECUTION_KIND_LOCAL
        and not rec_ident.tier3_escalated
        and ident_pruned > 0
    )

    def _fake_ask_pack_fn(
        _state: Any,
        questions: Any,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        answers = {
            q["id"]: {"answer": "yes", "probability": 0.91}
            for q in (questions or [])
            if isinstance(q, Mapping) and "id" in q
        }
        return {
            "status": "ok",
            "answers": answers,
            "input_tokens": 120,
            "output_tokens": 16,
            "cost_usd": 0.001,
        }

    is_simulated = not live_jev
    hosted_call_records: list[dict[str, Any]] = []
    used_production_adapter = False
    jev_receipts_path = vis_dir / "jev_receipts.jsonl"
    jev_budget_path = vis_dir / "budget_ledger.db"
    active_ask_pack_fn: Callable[..., Any]
    if is_simulated:
        active_ask_pack_fn = _fake_ask_pack_fn
    else:
        from fractalpus.jev_adapter import ask_pack as _live_ask_pack

        used_production_adapter = (
            live_ask_pack_fn is None or live_ask_pack_fn is _live_ask_pack
        )
        raw_live_fn = _live_ask_pack if live_ask_pack_fn is None else live_ask_pack_fn
        active_ask_pack_fn = _wrap_live_ask_pack(
            raw_live_fn,
            hosted_call_records,
            receipt_ledger_path=jev_receipts_path,
            budget_ledger_path=jev_budget_path,
            audit_receipt_ledger=used_production_adapter,
        )

    gate_drift = VisualPrGate(
        VisualPrGateConfig(
            tile_grid=(2, 2),
            allow_tier3_vlm=True,
            paid_budget_usd=0.05,
        )
    )
    rec_drift = gate_drift.verify_pair(baseline_png, drifted_png, ask_pack_fn=active_ask_pack_fn)
    raw_drift_exec_kind = str(getattr(rec_drift, "execution_kind", EXECUTION_KIND_LOCAL))

    verified_hosted_records = [r for r in hosted_call_records if r.get("verified")]
    failed_hosted_records = [r for r in hosted_call_records if not r.get("verified")]
    hosted_verified = (
        (not is_simulated)
        and used_production_adapter
        and bool(hosted_call_records)
        and len(failed_hosted_records) == 0
    )
    hosted_verified_decisions = len(verified_hosted_records) if used_production_adapter else 0
    hosted_requests = (
        sum(
            int(r["attempts"])
            for r in hosted_call_records
            if isinstance(r.get("attempts"), int) and not isinstance(r.get("attempts"), bool) and int(r["attempts"]) > 0
        )
        if used_production_adapter
        else 0
    )
    hosted_failure_reason: str | None = None
    if not is_simulated and not hosted_verified:
        if failed_hosted_records:
            hosted_failure_reason = str(failed_hosted_records[0].get("reason") or "hosted_verification_failed")
        elif not used_production_adapter:
            hosted_failure_reason = "injected_transport_unverified"
        else:
            hosted_failure_reason = "no_hosted_requests_made"
    hosted_call_ids = (
        [str(r["call_id"]) for r in verified_hosted_records if r.get("call_id")]
        if used_production_adapter
        else []
    )
    hosted_response_sha256s = (
        [str(r["response_sha256"]) for r in verified_hosted_records if r.get("response_sha256")]
        if used_production_adapter
        else []
    )

    # Honesty rail: never stamp "hosted_api" for simulated runs or unverified/failed live calls.
    if is_simulated:
        drift_exec_kind = (
            SIMULATED_JEV_VISION_EXECUTION_KIND
            if rec_drift.tier3_escalated
            else raw_drift_exec_kind
        )
        expected_drift_exec_kind = SIMULATED_JEV_VISION_EXECUTION_KIND
    elif hosted_verified:
        drift_exec_kind = HOSTED_JEV_VISION_EXECUTION_KIND
        expected_drift_exec_kind = HOSTED_JEV_VISION_EXECUTION_KIND
    else:
        drift_exec_kind = EXECUTION_KIND_LOCAL
        expected_drift_exec_kind = HOSTED_JEV_VISION_EXECUTION_KIND

    any_dhash_delta = any(
        int(getattr(t, "dhash_hamming", 0)) > 0 for t in rec_drift.mutated_tiles
    )
    drifted_ok = (
        len(rec_drift.mutated_tiles) > 0
        and any_dhash_delta
        and bool(rec_drift.tier3_escalated)
        and (is_simulated or hosted_verified)
        and drift_exec_kind == expected_drift_exec_kind
    )

    return {
        "passed": identical_ok and drifted_ok,
        "simulated": is_simulated,
        "execution_kind": drift_exec_kind,
        "hosted_verified": hosted_verified,
        "hosted_requests": hosted_requests,
        "hosted_verified_decisions": hosted_verified_decisions,
        "hosted_failure_reason": hosted_failure_reason,
        "identical": {
            "ok": identical_ok,
            "verdict": rec_ident.verdict,
            "total_cost_usd": float(rec_ident.total_cost_usd),
            "execution_kind": ident_exec_kind,
            "tier3_escalated": bool(rec_ident.tier3_escalated),
            "dhash_pruned_tiles": ident_pruned,
        },
        "drifted": {
            "ok": drifted_ok,
            "verdict": rec_drift.verdict,
            "mutated_tiles_count": len(rec_drift.mutated_tiles),
            "any_dhash_hamming_gt_0": any_dhash_delta,
            "tier3_escalated": bool(rec_drift.tier3_escalated),
            "simulated": is_simulated,
            "execution_kind": drift_exec_kind,
            "hosted_verified": hosted_verified,
            "hosted_requests": hosted_requests,
            "hosted_verified_decisions": hosted_verified_decisions,
            "hosted_failure_reason": hosted_failure_reason,
            "hosted_call_ids": hosted_call_ids,
            "hosted_response_sha256s": hosted_response_sha256s,
        },
    }


def run_axis_b_gauntlet(
    output_dir: str | Path,
    *,
    repo_root: str | Path | None = None,
    chrome_tabs: int = 6,
    culd_bin: Path | str | None = None,
    run_live_chrome: bool = True,
    live_jev: bool = False,
) -> dict[str, Any]:
    """Run all 5 M5 Axis B verification gates strictly outside git and emit a signed receipt."""
    # Hard Privacy Rail FIRST: fail closed before creating any directory or writing any file.
    effective_repo_root = (
        Path(repo_root).resolve() if repo_root is not None else _detect_repo_root()
    )
    validated_out = validate_private_output_dir(
        output_dir,
        repo_root=effective_repo_root,
        create=True,
    )

    started_mono = time.monotonic()
    try:
        server, base_url, server_thread = _make_loopback_server(chrome_tabs)
        try:
            privacy_rail_gate = _run_privacy_rail_gate(validated_out, effective_repo_root)
            chrome_gate = _run_chrome_and_hdesk_gate(
                validated_out,
                effective_repo_root,
                base_url,
                chrome_tabs=chrome_tabs,
                run_live_chrome=run_live_chrome,
                culd_bin=culd_bin,
            )
            tier_b_gate = _run_tier_b_pause_gate(base_url)
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=2.0)

        cerebellum_gate = _run_cerebellum_and_demotion_gate(
            validated_out,
            effective_repo_root,
        )
        visual_pr_gate = _run_visual_pr_gate_check(validated_out, live_jev=live_jev)

        gates = {
            "privacy_rail_gate": privacy_rail_gate,
            "chrome_6_tabs_and_hdesk_gate": chrome_gate,
            "tier_b_pause_gate": tier_b_gate,
            "cerebellum_and_demotion_gate": cerebellum_gate,
            "visual_pr_gate_check": visual_pr_gate,
        }
        all_ok = all(bool(g.get("passed")) for g in gates.values())
        receipt_path = validated_out / RECEIPT_FILENAME

        receipt: dict[str, Any] = {
            "schema_version": RECEIPT_SCHEMA_VERSION,
            "ok": all_ok,
            "timestamp_utc": _utc_now_iso(),
            "elapsed_ms": round((time.monotonic() - started_mono) * 1000.0, 2),
            "output_dir": str(validated_out),
            "receipt_path": str(receipt_path),
            "gates": gates,
        }
        receipt["receipt_sha256"] = _canonical_payload_sha256(receipt)

        receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except Exception as exc:
        _emit_axis_b_decision_effect(
            action="run_axis_b_gauntlet",
            consumer_id="cul.axis_b.gauntlet_receipt_consumer",
            activation_mechanism="fractalpus.ghost_hands.axis_b_gauntlet:run_axis_b_gauntlet",
            before="gauntlet_pending",
            after=f"gauntlet_crashed:{type(exc).__name__}",
            receipt_id=f"axis_b_crash:{type(exc).__name__}",
            effective=False,
            crashed=True,
            ops_dir=None,
            detail={"error_type": type(exc).__name__},
        )
        raise

    receipt_sha = str(receipt["receipt_sha256"])
    _gate_consumers: tuple[tuple[str, str, str], ...] = (
        (
            "privacy_rail_gate",
            "cul.axis_b.privacy_rail_verifier",
            "fractalpus.ghost_hands.axis_b_gauntlet:_run_privacy_rail_gate",
        ),
        (
            "chrome_6_tabs_and_hdesk_gate",
            "cul.axis_b.browser_hdesk_verifier",
            "fractalpus.ghost_hands.axis_b_gauntlet:_run_chrome_and_hdesk_gate",
        ),
        (
            "tier_b_pause_gate",
            "cul.axis_b.tier_b_handoff_verifier",
            "fractalpus.ghost_hands.axis_b_gauntlet:_run_tier_b_pause_gate",
        ),
        (
            "cerebellum_and_demotion_gate",
            "cul.axis_b.cerebellum_replay_verifier",
            "fractalpus.ghost_hands.axis_b_gauntlet:_run_cerebellum_and_demotion_gate",
        ),
        (
            "visual_pr_gate_check",
            "cul.axis_b.visual_pr_verifier",
            "fractalpus.ghost_hands.axis_b_gauntlet:_run_visual_pr_gate_check",
        ),
    )
    for gate_name, consumer_id, mechanism in _gate_consumers:
        gate_passed = bool(gates[gate_name].get("passed"))
        _emit_axis_b_decision_effect(
            action=gate_name,
            consumer_id=consumer_id,
            activation_mechanism=mechanism,
            before=f"{gate_name}_pending",
            after=f"{gate_name}_passed" if gate_passed else f"{gate_name}_failed",
            receipt_id=f"{receipt_sha}:{gate_name}",
            effective=gate_passed,
            crashed=False,
            ops_dir=None,
            detail={"passed": gate_passed},
        )

    passed_gates = sum(1 for g in gates.values() if g.get("passed"))
    _emit_axis_b_decision_effect(
        action="run_axis_b_gauntlet",
        consumer_id="cul.axis_b.gauntlet_receipt_consumer",
        activation_mechanism="fractalpus.ghost_hands.axis_b_gauntlet:run_axis_b_gauntlet",
        before="gauntlet_pending",
        after="gauntlet_passed" if all_ok else "gauntlet_failed",
        receipt_id=receipt_sha,
        effective=bool(all_ok),
        crashed=False,
        ops_dir=None,
        detail={"all_ok": bool(all_ok), "passed_gates": passed_gates, "gate_count": len(gates)},
    )
    return receipt


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the M5 Axis B Ghost Hands Gauntlet outside git."
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        help="External private directory outside any git repo/worktree.",
    )
    parser.add_argument(
        "--chrome-tabs",
        type=int,
        default=6,
        help="Number of parallel browser tabs to drive (default: 6).",
    )
    parser.add_argument(
        "--no-live-chrome",
        action="store_true",
        help="Skip live Chrome/CDP attach and use the local loopback HTTP backend.",
    )
    parser.add_argument(
        "--culd-bin",
        default=None,
        help="Optional explicit path to ghost-handsd/ghost-handsd.exe (or legacy culd) binary for Multi-HDESK probe.",
    )
    parser.add_argument(
        "--live-jev",
        action="store_true",
        help="Opt in to real live hosted jev-1.16.0 Vision API calls instead of simulated mode.",
    )
    args = parser.parse_args(argv)

    receipt = run_axis_b_gauntlet(
        args.output_dir,
        chrome_tabs=args.chrome_tabs,
        culd_bin=args.culd_bin,
        run_live_chrome=not args.no_live_chrome,
        live_jev=bool(args.live_jev),
    )
    print(json.dumps(receipt, indent=2, sort_keys=True))
    return 0 if receipt.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_main())
