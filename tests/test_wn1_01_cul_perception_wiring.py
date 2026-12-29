"""Behavioral wiring tests for the WN1-01 fractalpus.ghost_hands perception & Ghost Hands modules.

Verifies live public entrypoints, real behavioral outputs/state changes,
paired invoked + effective capability ledger rows (DecisionContractV1,
DecisionEffectV1, provenance == "live_execution", behavioral_delta.changed,
non-zero operational_credit, zero downgrades), live downstream consumer
consumption for modality_router / defect_board_filer / dogfood_browser_swarm,
and unbounded dynamic backpressure in browser_farm_v2 and choreographer.
"""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
from pathlib import Path
import socket
import struct
import sys
from typing import Any
import zlib

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus.ghost_hands import (  # noqa: E402
    ab_diff_runner,
    auto_pr_visual_reflex,
    autonomic_bootstrap,
    axis_b_gauntlet,
    binary_installer,
    blood_browser_adapter,
    blood_browser_installer,
    browser_farm_v2,
    cdp_channel,
    cerebellum_daemon,
    choreographer,
    counterfactual_harness,
    culd_client,
    defect_board_filer,
    defect_emitter,
    defect_ticket,
    desktop_matrix,
    dogfood_browser_swarm,
    dogfood_chaos_probes,
    dogfood_loopback_server,
    dogfood_native_gui,
    dogfood_rate_limiter,
    dogfood_redactor,
    element_store,
    errors as cul_errors,
    ghost_hands,
    grounding_cascade,
    hdesk_barrier,
    hybrid_dispatch,
    jev_vision_pyramid,
    modality_router,
)
from fractalpus.ghost_hands.native_bridge import NativeBridge  # noqa: E402
from fractalpus.ghost_hands import pool_scheduler  # noqa: E402
from fractalpus.ghost_hands.pool_scheduler import PoolScheduler  # noqa: E402
from fractalpus.octopus_ledger.emitter import read_ledger_events  # noqa: E402


@pytest.fixture
def ops_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ops = tmp_path / "ops"
    ops.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops))
    return ops


def _events_for_organ(ops_dir: Path, organ_id: str) -> list[dict[str, Any]]:
    return [
        ev
        for ev in read_ledger_events(ops_dir=ops_dir)
        if ev.get("organ_id") == organ_id
    ]


def _assert_paired_effective(
    ops_dir: Path,
    organ_id: str,
    *,
    action: str | None = None,
) -> list[dict[str, Any]]:
    events = _events_for_organ(ops_dir, organ_id)
    if action is not None:
        events = [
            ev
            for ev in events
            if isinstance(ev.get("detail"), dict)
            and ev["detail"].get("action") == action
        ]
    invoked = [e for e in events if e.get("event_type") == "invoked"]
    effective = [e for e in events if e.get("event_type") == "effective"]
    assert invoked, f"expected invoked event for {organ_id} (action={action}), got {events}"
    assert effective, f"expected effective event for {organ_id} (action={action}), got {events}"

    inv_by_exec = {
        str(e.get("execution_id") or ""): e
        for e in invoked
        if e.get("execution_id")
    }
    matched = 0
    for eff in effective:
        exec_id = str(eff.get("execution_id") or "")
        assert exec_id, f"missing execution_id on effective event for {organ_id}: {eff}"
        assert exec_id in inv_by_exec, (
            f"effective event {exec_id} missing paired invoked event for {organ_id}"
        )
        assert eff.get("provenance") == "live_execution"
        assert inv_by_exec[exec_id].get("provenance") == "live_execution"
        detail = eff.get("detail") or {}
        assert detail.get("decision_effect_state") == "EFFECTIVE"
        assert float(detail.get("operational_credit", 0.0)) > 0.0
        assert not detail.get("downgraded", False)
        contract = detail.get("decision_contract") or {}
        effect = detail.get("decision_effect") or {}
        assert contract.get("schema_version") == "DecisionContractV1"
        assert effect.get("schema_version") == "DecisionEffectV1"
        delta = effect.get("behavioral_delta") or {}
        assert delta.get("changed") is True
        matched += 1
    assert matched >= 1
    return effective


def _events_for_action(
    ops_dir: Path,
    organ_id: str,
    action: str,
) -> list[dict[str, Any]]:
    return [
        ev
        for ev in _events_for_organ(ops_dir, organ_id)
        if isinstance(ev.get("detail"), dict) and ev["detail"].get("action") == action
    ]


def _assert_invoked_no_effective(
    ops_dir: Path,
    organ_id: str,
    *,
    action: str,
    expected_provenance: str | None = None,
    expected_after: str | None = None,
) -> list[dict[str, Any]]:
    events = _events_for_action(ops_dir, organ_id, action)
    invoked = [e for e in events if e.get("event_type") == "invoked"]
    effective = [e for e in events if e.get("event_type") == "effective"]
    assert invoked, f"expected invoked event for {organ_id} (action={action}), got {events}"
    assert not effective, (
        f"expected NO effective event for {organ_id} (action={action}), got {effective}"
    )
    last_inv = invoked[-1]
    if expected_provenance is not None:
        assert last_inv.get("provenance") == expected_provenance
    detail = last_inv.get("detail") or {}
    assert float(detail.get("operational_credit", 0.0)) == 0.0
    effect = detail.get("decision_effect") or {}
    assert effect.get("schema_version") == "DecisionEffectV1"
    assert effect.get("claimed_state") == "INVOKED"
    delta = effect.get("behavioral_delta") or {}
    assert delta.get("changed") is False
    if expected_after is not None:
        assert delta.get("after") == expected_after
    return invoked


# ---------------------------------------------------------------------------
# 1. ab_diff_runner
# ---------------------------------------------------------------------------


def test_ab_diff_runner_wiring(ops_dir: Path) -> None:
    baseline = ab_diff_runner.TabSnapshot(
        url="http://127.0.0.1:8000/home",
        role="baseline",
        dom_state={"title": "Home", "text": "Welcome home"},
        screenshot_dhash="0000000000000000",
    )
    candidate = ab_diff_runner.TabSnapshot(
        url="http://127.0.0.1:8000/home",
        role="candidate",
        dom_state={"title": "Home", "text": "Welcome home"},
        screenshot_dhash="0000000000000000",
    )
    receipt = ab_diff_runner.compare_tab_snapshots(baseline, candidate)
    assert receipt.schema_version == "fractalpus.ghost_hands.ab_diff.v1"
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.ab_diff_runner")


# ---------------------------------------------------------------------------
# 2. auto_pr_visual_reflex
# ---------------------------------------------------------------------------


def test_auto_pr_visual_reflex_wiring(ops_dir: Path, tmp_path: Path) -> None:
    outcomes_path = tmp_path / "cul_outcomes.jsonl"
    written = auto_pr_visual_reflex.append_cul_outcome(
        {"pr": 101, "status": "passed", "visual_diff": 0.0},
        outcomes_path=outcomes_path,
    )
    assert written == outcomes_path
    assert outcomes_path.is_file()
    lines = [
        json.loads(line)
        for line in outcomes_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert lines and lines[0]["pr"] == 101
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.auto_pr_visual_reflex")


# ---------------------------------------------------------------------------
# 3. autonomic_bootstrap
# ---------------------------------------------------------------------------


def test_autonomic_bootstrap_wiring(ops_dir: Path, tmp_path: Path) -> None:
    result = autonomic_bootstrap.discover_desktop_windows(
        repo_root=tmp_path,
        desktop_tier="isolated_hdesk",
        query="nonexistent_window_query_wn1_01",
    )
    assert isinstance(result, dict)
    assert "windows" in result
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.autonomic_bootstrap")


# ---------------------------------------------------------------------------
# 4. axis_b_gauntlet
# ---------------------------------------------------------------------------


def test_axis_b_gauntlet_wiring(ops_dir: Path, tmp_path: Path) -> None:
    fake_repo = tmp_path / "fake_repo"
    fake_repo.mkdir(parents=True, exist_ok=True)
    out_dir = tmp_path / "private_axis_b_out"
    report = axis_b_gauntlet.run_axis_b_gauntlet(
        out_dir,
        repo_root=fake_repo,
        chrome_tabs=1,
        run_live_chrome=False,
        live_jev=False,
    )
    assert isinstance(report, dict)
    assert out_dir.exists()
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.axis_b_gauntlet")


# ---------------------------------------------------------------------------
# 5. binary_installer
# ---------------------------------------------------------------------------


def test_binary_installer_wiring(ops_dir: Path, tmp_path: Path) -> None:
    bin_dir = tmp_path / "cul_bins"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in ("cul_cli.exe", "culd.exe"):
        (bin_dir / name).write_bytes(b"MZ_FAKE_BINARY_PAYLOAD")
    res = binary_installer.verify_installed_binaries(
        target_dir=bin_dir,
        expected_names=("cul_cli.exe", "culd.exe"),
    )
    assert res["ok"] is True
    assert not res.get("missing")
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.binary_installer")


# ---------------------------------------------------------------------------
# 6. blood_browser_adapter
# ---------------------------------------------------------------------------


class _FakeBloodClient:
    def __init__(self, sidecar_id: str) -> None:
        self.sidecar_id = sidecar_id
        self.closed = False

    def is_alive(self) -> bool:
        return not self.closed

    def close(self) -> None:
        self.closed = True


def test_blood_browser_adapter_wiring(ops_dir: Path) -> None:
    pool = blood_browser_adapter.BloodBrowserSidecarPool(
        client_factory=lambda sid: _FakeBloodClient(sid),
        headroom_probe=lambda: {"free_ram_gb": 16.0, "cpu_percent": 10.0},
    )
    sidecar_id, client = pool.acquire()
    assert sidecar_id
    assert isinstance(client, _FakeBloodClient)
    assert client.is_alive() is True
    pool.close()
    assert client.closed is True
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.blood_browser_adapter")


# ---------------------------------------------------------------------------
# 7. blood_browser_installer
# ---------------------------------------------------------------------------


def test_blood_browser_installer_wiring(ops_dir: Path) -> None:
    probe = blood_browser_installer.probe_blood_browser_runtime(force=True)
    assert probe is not None
    assert hasattr(probe, "available")
    if probe.available:
        _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.blood_browser_installer")
    else:
        events = _events_for_organ(ops_dir, "fractalpus.ghost_hands.blood_browser_installer")
        invoked = [e for e in events if e.get("event_type") == "invoked"]
        effective = [e for e in events if e.get("event_type") == "effective"]
        assert invoked, f"expected invoked event for fractalpus.ghost_hands.blood_browser_installer, got {events}"
        assert not effective, (
            f"unexpected effective event when probe.available is False: {effective}"
        )
        assert invoked[-1].get("provenance") == "live_execution"
        detail = invoked[-1].get("detail") or {}
        assert detail.get("decision_effect_state") == "INVOKED"


# ---------------------------------------------------------------------------
# 8. browser_farm_v2 (plus dynamic backpressure / zero invented cap check)
# ---------------------------------------------------------------------------


def test_browser_farm_v2_wiring_and_unbounded_backpressure(ops_dir: Path) -> None:
    low_ram_gov = browser_farm_v2.DynamicFarmGovernor(
        min_free_ram_gb=2.0,
        per_tab_ram_mb=128.0,
        headroom_probe=lambda: {"free_ram_bytes": 4 * 1024**3, "cpu_count": 4},
    )
    high_ram_gov = browser_farm_v2.DynamicFarmGovernor(
        min_free_ram_gb=2.0,
        per_tab_ram_mb=128.0,
        headroom_probe=lambda: {"free_ram_bytes": 64 * 1024**3, "cpu_count": 32},
    )
    # Unbounded dynamic scaling: higher live RAM headroom yields strictly higher concurrency.
    high_conc, _ = high_ram_gov.compute_admissible_concurrency()
    low_conc, _ = low_ram_gov.compute_admissible_concurrency()
    assert high_conc > low_conc

    backoff = asyncio.run(high_ram_gov.record_429("example.test", retry_after=1.0))
    assert backoff >= 1.0
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.browser_farm_v2")


# ---------------------------------------------------------------------------
# 9. cdp_channel
# ---------------------------------------------------------------------------


class _FakeCDPTransport:
    def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        return {"ok": True, "method": method, "params": params or {}}

    def close(self) -> None:
        return None


def test_cdp_channel_wiring(ops_dir: Path) -> None:
    mgr = cdp_channel.CDPChannelManager(
        _FakeCDPTransport(),
        allowlist=cdp_channel.TargetAllowlist(
            allowed_origins=("http://127.0.0.1:8080",),
            allow_loopback=True,
        ),
    )
    tab = mgr.register_tab(
        "tab-1",
        "sess-1",
        "http://127.0.0.1:8080",
        url="http://127.0.0.1:8080/app",
    )
    assert tab.target_id == "tab-1"
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.cdp_channel")


# ---------------------------------------------------------------------------
# 10. cerebellum_daemon
# ---------------------------------------------------------------------------


def test_cerebellum_daemon_wiring(ops_dir: Path, tmp_path: Path) -> None:
    store = cerebellum_daemon.PlaybookStore(tmp_path / "playbooks")
    pb = cerebellum_daemon.CompiledPlaybook(
        playbook_id="pb-wn1-01",
        workflow_name="demo_click_submit",
        source_trajectory_ids=["traj-1"],
    )
    pb.playbook_sha256 = pb.compute_sha256()
    registered = store.register(pb)
    assert Path(registered).is_file()
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.cerebellum_daemon")


# ---------------------------------------------------------------------------
# 11. choreographer (plus dynamic concurrency / zero invented cap check)
# ---------------------------------------------------------------------------


def test_choreographer_wiring_and_unbounded_concurrency(
    ops_dir: Path,
    tmp_path: Path,
) -> None:
    small_host = choreographer.compute_dynamic_concurrency(
        {"free_ram_bytes": 4 * 1024**3, "cpu_count": 4},
        ram_per_lane_bytes=512 * 1024**2,
    )
    large_host = choreographer.compute_dynamic_concurrency(
        {"free_ram_bytes": 128 * 1024**3, "cpu_count": 64},
        ram_per_lane_bytes=512 * 1024**2,
    )
    # Unbounded dynamic scaling: larger host headroom yields strictly more lanes.
    small_val = int(small_host.get("admissible_lanes") or small_host.get("recommended_lanes") or small_host.get("concurrency") or 0)
    large_val = int(large_host.get("admissible_lanes") or large_host.get("recommended_lanes") or large_host.get("concurrency") or 0)
    assert large_val > small_val

    orch = choreographer.MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / "choreo_artifacts",
    )
    try:
        plan = choreographer.ChoreographyPlan(
            plan_id="plan-wn1-01",
            lanes=(),
            description="empty plan wiring check",
            provenance="live_execution",
        )
        receipt = orch.run(plan)
        assert receipt is not None
    finally:
        orch.close()
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.choreographer")


# ---------------------------------------------------------------------------
# 12. counterfactual_harness
# ---------------------------------------------------------------------------


def test_counterfactual_harness_wiring(ops_dir: Path) -> None:
    defects = counterfactual_harness.evaluate_variant_dom_defects(
        "<html><body><h1>500 Internal Server Error</h1></body></html>",
        cdp_categories=("http_5xx",),
    )
    assert isinstance(defects, list)
    assert len(defects) >= 1
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.counterfactual_harness")


# ---------------------------------------------------------------------------
# 13. culd_client
# ---------------------------------------------------------------------------


def test_culd_client_wiring(ops_dir: Path) -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    client = culd_client.CuldClient(host="127.0.0.1", port=port, timeout=2.0)
    try:
        connected = client.connect()
        assert connected is client
    finally:
        client.close()
        srv.close()
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.culd_client")


# ---------------------------------------------------------------------------
# 14 & 15 & 24. defect_emitter -> defect_board_filer -> dogfood_reporter
# (Live downstream consumer consumption for defect_board_filer)
# ---------------------------------------------------------------------------


def test_defect_pipeline_emitter_filer_reporter_wiring(
    ops_dir: Path,
    tmp_path: Path,
) -> None:
    record = defect_emitter.build_dogfood_defect_record(
        track="browser",
        defect_domain="web",
        defect_class="http_5xx",
        severity="P1",
        normalized_target="http://127.0.0.1:8000/checkout",
        step_or_action="navigate",
        error_code_class="HTTP_500",
        title="Checkout endpoint returned 500",
        observed_evidence="status=500 body=Internal error",
    )
    assert record["severity"] == "P1"
    defects_path = tmp_path / "defects.jsonl"
    defect_emitter.append_defect_jsonl(defects_path, record)
    assert defects_path.is_file()
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.defect_emitter")

    labels = defect_board_filer.labels_for_severity("P1")
    assert isinstance(labels, list) and len(labels) >= 1

    triage_root = tmp_path / "triage"
    filing = defect_board_filer.triage_and_file_defect(
        record,
        triage_root=triage_root,
        mode="dry-run",
        run_hygiene_check=False,
    )
    assert isinstance(filing, dict)
    assert filing.get("status") or filing.get("mode")
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.defect_board_filer")
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.dogfood_reporter")


# ---------------------------------------------------------------------------
# 16. defect_ticket
# ---------------------------------------------------------------------------


def test_defect_ticket_wiring(ops_dir: Path) -> None:
    found = defect_ticket.detect_html_defects(
        "<html><body><script>console.log('unclosed')</body></html>"
    )
    assert isinstance(found, list)
    assert len(found) >= 1
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.defect_ticket")


# ---------------------------------------------------------------------------
# 17. desktop_matrix
# ---------------------------------------------------------------------------


class _FakeCuldClient:
    def send_command(self, method: str, params: dict[str, Any] | None = None) -> str:
        return json.dumps(
            {
                "id": 1,
                "ok": True,
                "result": {
                    "ok": True,
                    "lease_id": "lease-wn1-01",
                    "desktop_name": "cul_hdesk_wn1_01",
                    "hdesk_handle": 1001,
                },
                "lease_id": "lease-wn1-01",
                "desktop_name": "cul_hdesk_wn1_01",
                "hdesk_handle": 1001,
            }
        )


def test_desktop_matrix_wiring(ops_dir: Path, tmp_path: Path) -> None:
    matrix = desktop_matrix.DesktopMatrix(
        repo_root=tmp_path,
        culd_client=_FakeCuldClient(),  # type: ignore[arg-type]
    )
    lease = matrix.create_isolated_desktop("lease-wn1-01", "wn1-01 wiring verification")
    assert lease.lease_id == "lease-wn1-01"
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.desktop_matrix")


# ---------------------------------------------------------------------------
# 18 & 20 & 22. dogfood_loopback_server + dogfood_rate_limiter + dogfood_browser_swarm
# (Live downstream consumer consumption for dogfood_browser_swarm)
# ---------------------------------------------------------------------------


def test_dogfood_browser_swarm_loopback_and_rate_limiter_wiring(
    ops_dir: Path,
    tmp_path: Path,
) -> None:
    srv = dogfood_loopback_server.DogfoodLoopbackServer()
    srv.start()
    try:
        assert srv.port > 0
        limiter = dogfood_rate_limiter.DomainRateLimiter()
        wait_s = asyncio.run(limiter.acquire("127.0.0.1"))
        assert wait_s >= 0.0
        limiter.record_http_status("127.0.0.1", 200)
        _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.dogfood_rate_limiter")

        captcha_hit = dogfood_browser_swarm.detect_captcha_gate(
            "Please complete the reCAPTCHA verification to continue",
        )
        assert captcha_hit is not None

        defects_out = tmp_path / "swarm_defects.jsonl"
        written = dogfood_browser_swarm.write_redacted_defects_jsonl(
            defects_out,
            [
                {
                    "defect_class": "captcha_gate",
                    "severity": "P2",
                    "title": "CAPTCHA gate encountered on loopback login",
                    "url": f"http://127.0.0.1:{srv.port}/login",
                }
            ],
        )
        assert defects_out.is_file()
        assert written is not None
        _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.dogfood_browser_swarm")
    finally:
        srv.stop()
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.dogfood_loopback_server")


# ---------------------------------------------------------------------------
# 19. dogfood_chaos_probes
# ---------------------------------------------------------------------------


def test_dogfood_chaos_probes_wiring(ops_dir: Path) -> None:
    probe = dogfood_chaos_probes.run_opaque_black_synthetic_probe()
    assert isinstance(probe, dict)
    assert probe.get("passed") is True
    assert probe.get("frame_analysis", {}).get("is_opaque_black") is True
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.dogfood_chaos_probes")


# ---------------------------------------------------------------------------
# 21. dogfood_native_gui
# ---------------------------------------------------------------------------


def test_dogfood_native_gui_wiring(ops_dir: Path) -> None:
    lanes = dogfood_native_gui.compute_dynamic_hdesk_lane_count(
        4,
        available_ram_mb=16384.0,
    )
    assert isinstance(lanes, dict)
    assert int(lanes.get("effective_hdesk_count") or 0) >= 1
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.dogfood_native_gui")


# ---------------------------------------------------------------------------
# 23. dogfood_redactor
# ---------------------------------------------------------------------------


def test_dogfood_redactor_wiring(ops_dir: Path) -> None:
    synthetic_token = "sk-" + "secret-token-1234567890abcdef"
    scrubbed, hits = dogfood_redactor.scrub_text(
        f"Bearer {synthetic_token}",
    )
    assert synthetic_token not in scrubbed
    assert len(hits) >= 1
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.dogfood_redactor")


# ---------------------------------------------------------------------------
# 25. element_store
# ---------------------------------------------------------------------------


def test_element_store_wiring(ops_dir: Path, tmp_path: Path) -> None:
    store = element_store.ElementStore(tmp_path / "elements.db")
    try:
        store.upsert(
            "http://127.0.0.1:8000",
            "/form",
            "submit_form",
            role_tag="button",
            visible_text="Submit Form",
            viewport_hash="vp-1",
            locator={"css": "#submit-btn"},
        )
        count = store.record_success("http://127.0.0.1:8000", "/form", "submit_form")
        assert count >= 1
    finally:
        store.close()
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.element_store")


# ---------------------------------------------------------------------------
# 26. errors
# ---------------------------------------------------------------------------


def test_errors_wiring(ops_dir: Path) -> None:
    err = cul_errors.CulError("transient timeout", code="CUL_TIMEOUT")
    assert err.code == "CUL_TIMEOUT"
    _ = cul_errors.is_retryable_error(err)
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.errors")


# ---------------------------------------------------------------------------
# 27, 30, 32. modality_router -> hybrid_dispatch -> ghost_hands
# (Live downstream consumer consumption for modality_router)
# ---------------------------------------------------------------------------


def test_modality_router_hybrid_dispatch_ghost_hands_wiring(
    ops_dir: Path,
    tmp_path: Path,
) -> None:
    store = element_store.ElementStore(tmp_path / "router_elements.db")
    scheduler = PoolScheduler(tmp_path / "pool_sched.db")
    try:
        bridge = NativeBridge(allowed_origins=("http://127.0.0.1:8000",))
        router = modality_router.CulModalityRouter(
            store,
            bridge,
            scheduler,
            dom_handler=lambda query, app_origin, route_pattern, viewport_hash, params: {
                "ok": True,
                "handled_by": "dom",
                "query": query,
            },
        )
        route_res = router.route(
            "click_login",
            app_origin="http://127.0.0.1:8000",
            route_pattern="/login",
            viewport_hash="vp-login",
            action="click",
            params={"selector": "#login"},
        )
        assert route_res is not None
        _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.modality_router")

        dispatcher = hybrid_dispatch.HybridDispatcher(
            element_store=store,
            modality_router=router,
            a11y_ref_lookup=lambda tab, target, origin: {
                "ref": "btn-login",
                "selector": "#login",
            },
            cdp_invoker=lambda tab, target, origin: {
                "ok": True,
                "via": "cdp",
                "target": target,
            },
            vision_fallback=lambda *args, **kwargs: {
                "ok": True,
                "via": "vision",
                "x": 10,
                "y": 10,
            },
        )
        disp_res = dispatcher.dispatch(
            tab="tab-login",
            target="click_login",
            origin="http://127.0.0.1:8000",
            route_pattern="/login",
            viewport_hash="vp-login",
        )
        assert disp_res is not None
        _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.hybrid_dispatch")

        gh = ghost_hands.GhostHands(
            modality_router=router,
            hybrid_dispatcher=dispatcher,
        )
        gh_res = gh.act_universal(
            {
                "surface": "browser",
                "goal": "open_dashboard",
                "query": "open_dashboard",
                "url": "http://127.0.0.1:8000/dashboard",
                "app_origin": "http://127.0.0.1:8000",
                "route_pattern": "/dashboard",
                "action": "browse",
            },
            backend=lambda spec: {"ok": True, "handled": True, "spec": dict(spec)},
        )
        assert gh_res is not None
        assert gh_res.get("ok") is True
        _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.ghost_hands")
    finally:
        scheduler.close()
        store.close()


# ---------------------------------------------------------------------------
# 28. grounding_cascade
# ---------------------------------------------------------------------------


def test_grounding_cascade_wiring(ops_dir: Path) -> None:
    target = grounding_cascade.GroundingTarget(
        target_id="btn-save",
        role="button",
        name="Save",
    )
    ax_nodes = [
        {
            "role": "button",
            "name": "Save",
            "bbox": (10, 20, 80, 30),
            "node_id": "btn-save",
        }
    ]
    receipt = grounding_cascade.resolve_tier0_axtree(target, ax_nodes)
    assert receipt.hit is True
    assert receipt.tier_used == "tier0_axtree"
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.grounding_cascade")


# ---------------------------------------------------------------------------
# 29. hdesk_barrier
# ---------------------------------------------------------------------------


def test_hdesk_barrier_wiring(ops_dir: Path) -> None:
    terminated: list[int] = []
    registry = hdesk_barrier.DeterministicTeardownRegistry(
        pid_terminator=lambda pid: (terminated.append(pid) or True),
    )
    registry.register_process(999999)
    report = registry.teardown_all()
    assert 999999 in terminated
    assert report.errors == 0
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.hdesk_barrier")


# ---------------------------------------------------------------------------
# 31. jev_vision_pyramid
# ---------------------------------------------------------------------------


def _make_rgba_png_1x1() -> bytes:
    """Build a minimal valid 1x1 RGBA (color_type=6) PNG using stdlib only."""

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    # 1 scanline: filter byte 0 + 1 RGBA pixel (255, 0, 0, 255)
    raw = b"\x00\xff\x00\x00\xff"
    idat = zlib.compress(raw)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


_PNG_1X1 = _make_rgba_png_1x1()


def test_jev_vision_pyramid_wiring(ops_dir: Path) -> None:
    def _fake_ask_pack(
        _state: dict[str, Any],
        questions: list[dict[str, Any]],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        return {
            "model": "jev-1.16.0",
            "answers": {
                q["id"]: {
                    "noul": 0.95,
                    "top": 0.0,
                    "left": 0.0,
                    "bottom": 1.0,
                    "right": 1.0,
                    "confidence": 0.95,
                }
                for q in questions
            },
        }

    pyramid = jev_vision_pyramid.JevVisualPyramid(
        ask_pack_fn=_fake_ask_pack,
        coarse_grid=(1, 1),
    )
    res = pyramid.locate(_PNG_1X1, "target")
    assert res is not None
    _assert_paired_effective(ops_dir, "fractalpus.ghost_hands.jev_vision_pyramid")


# ---------------------------------------------------------------------------
# Pass-1 Astra negative-path regressions (Findings 1-7)
# ---------------------------------------------------------------------------


def _make_fake_vision_ask_pack(*, noul: float = 0.95) -> Any:
    def _ask_pack(
        _state: dict[str, Any],
        questions: list[dict[str, Any]],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        return {
            "model": "jev-1.16.0",
            "answers": {
                q["id"]: {
                    "noul": noul,
                    "top": 0.0,
                    "left": 0.0,
                    "bottom": 1.0,
                    "right": 1.0,
                    "confidence": noul,
                }
                for q in questions
            },
        }

    return _ask_pack


def test_finding1_cul_route_result_success_and_vision_focus_telemetry(
    ops_dir: Path,
    tmp_path: Path,
) -> None:
    stats = modality_router.CulRouteStats(selected_tier=modality_router.CulTier.VISION_FALLBACK)
    res_ok_false = modality_router.CulRouteResult(
        selected_tier=modality_router.CulTier.VISION_FALLBACK,
        value={"ok": False, "error": "target_not_found"},
        stats=stats,
        error=None,
    )
    assert res_ok_false.success is False

    res_abstained = modality_router.CulRouteResult(
        selected_tier=modality_router.CulTier.VISION_FALLBACK,
        value={"abstained": True, "abstain_reason": "low_confidence"},
        stats=stats,
        error=None,
    )
    assert res_abstained.success is False

    res_ok_true = modality_router.CulRouteResult(
        selected_tier=modality_router.CulTier.VISION_FALLBACK,
        value={"ok": True},
        stats=stats,
        error=None,
    )
    assert res_ok_true.success is True

    store = element_store.ElementStore(tmp_path / "f1_elements.db")
    scheduler = PoolScheduler(tmp_path / "f1_pool.db", paid_budget_usd=1.0)
    try:
        bridge = NativeBridge(allowed_origins=("http://127.0.0.1:8000",))

        def _neg_vision(
            query: str,
            app_origin: str,
            route_pattern: str,
            viewport_hash: str,
            params: dict[str, Any],
        ) -> dict[str, Any]:
            return {
                "ok": False,
                "error": "vision_miss",
                "focus_theft_events": 1,
                "external_focus_change_events": 2,
                "focus_theft_verified": False,
            }

        neg_router = modality_router.CulModalityRouter(
            store,
            bridge,
            scheduler,
            vision_handler=_neg_vision,
        )
        route_neg = neg_router.route(
            "missing_btn",
            app_origin="http://127.0.0.1:8000",
            route_pattern="/app",
            viewport_hash="vp-f1",
            allow_free_tiers=False,
            allow_vision=True,
        )
        assert route_neg.selected_tier is None
        assert route_neg.success is False

        neg_dispatcher = hybrid_dispatch.HybridDispatcher(
            element_store=store,
            modality_router=neg_router,
        )
        neg_receipt = neg_dispatcher.dispatch(
            tab="tab-f1-neg",
            target="missing_btn",
            origin="http://127.0.0.1:8000",
            route_pattern="/app",
            viewport_hash="vp-f1",
            force_vision=True,
            image=_PNG_1X1,
        )
        assert neg_receipt.ok is False
        assert neg_receipt.focus_theft_events == 1
        assert neg_receipt.details["focus_theft_events"] == 1
        assert neg_receipt.details["external_focus_change_events"] == 2
        assert neg_receipt.details["focus_theft_verified"] is False

        def _pos_vision(
            query: str,
            app_origin: str,
            route_pattern: str,
            viewport_hash: str,
            params: dict[str, Any],
        ) -> dict[str, Any]:
            return {
                "ok": True,
                "bbox": [0, 0, 10, 10],
                "focus_theft_events": 0,
                "external_focus_change_events": 3,
                "focus_theft_verified": True,
            }

        pos_router = modality_router.CulModalityRouter(
            store,
            bridge,
            scheduler,
            vision_handler=_pos_vision,
        )
        pos_dispatcher = hybrid_dispatch.HybridDispatcher(
            element_store=store,
            modality_router=pos_router,
        )
        pos_receipt = pos_dispatcher.dispatch(
            tab="tab-f1-pos",
            target="present_btn",
            origin="http://127.0.0.1:8000",
            route_pattern="/app",
            viewport_hash="vp-f1",
            force_vision=True,
            image=_PNG_1X1,
        )
        assert pos_receipt.ok is True
        assert pos_receipt.focus_theft_events == 0
        assert pos_receipt.details["focus_theft_events"] == 0
        assert pos_receipt.details["external_focus_change_events"] == 3
        assert pos_receipt.details["focus_theft_verified"] is True
    finally:
        scheduler.close()
        store.close()


def test_finding2_hybrid_dispatch_forwards_image_params_to_jev_vision_handler(
    ops_dir: Path,
    tmp_path: Path,
) -> None:
    pyramid = jev_vision_pyramid.JevVisualPyramid(
        ask_pack_fn=_make_fake_vision_ask_pack(noul=0.95),
        coarse_grid=(1, 1),
    )
    direct_handler = jev_vision_pyramid.make_jev_vision_handler(pyramid)
    direct_res = direct_handler(
        "submit_btn",
        "http://127.0.0.1:8000",
        "/checkout",
        "vp-direct",
        {"image": _PNG_1X1},
    )
    assert direct_res["ok"] is True

    captured: dict[str, Any] = {}

    def _capturing_vision(
        query: str,
        app_origin: str,
        route_pattern: str,
        viewport_hash: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        captured["query"] = query
        captured["app_origin"] = app_origin
        captured["route_pattern"] = route_pattern
        captured["viewport_hash"] = viewport_hash
        captured["params"] = dict(params)
        return {"ok": True, "bbox": [0, 0, 1, 1]}

    store = element_store.ElementStore(tmp_path / "f2_elements.db")
    scheduler = PoolScheduler(tmp_path / "f2_pool.db", paid_budget_usd=1.0)
    try:
        bridge = NativeBridge(allowed_origins=("http://127.0.0.1:8000",))
        cap_router = modality_router.CulModalityRouter(
            store,
            bridge,
            scheduler,
            vision_handler=_capturing_vision,
        )
        cap_dispatcher = hybrid_dispatch.HybridDispatcher(
            element_store=store,
            modality_router=cap_router,
        )
        cap_receipt = cap_dispatcher.dispatch(
            tab="tab-f2-cap",
            target="submit_btn",
            origin="http://127.0.0.1:8000",
            route_pattern="/checkout/step2",
            viewport_hash="vp-1280x720",
            force_vision=True,
            image=_PNG_1X1,
        )
        assert cap_receipt.ok is True
        assert captured["route_pattern"] == "/checkout/step2"
        assert captured["viewport_hash"] == "vp-1280x720"
        assert captured["params"]["image"] == _PNG_1X1
        assert captured["params"]["image_path"] == _PNG_1X1
        assert captured["params"]["screenshot_path"] == _PNG_1X1

        wired_router = modality_router.CulModalityRouter(
            store,
            bridge,
            scheduler,
            vision_pyramid=pyramid,
        )
        wired_dispatcher = hybrid_dispatch.HybridDispatcher(
            element_store=store,
            modality_router=wired_router,
        )
        wired_receipt = wired_dispatcher.dispatch(
            tab="tab-f2-wired",
            target="submit_btn",
            origin="http://127.0.0.1:8000",
            route_pattern="/checkout/step2",
            viewport_hash="vp-1280x720",
            force_vision=True,
            image=_PNG_1X1,
        )
        assert wired_receipt.ok is True
    finally:
        scheduler.close()
        store.close()


def test_finding3_modality_router_ledger_redacts_raw_query(
    ops_dir: Path,
    tmp_path: Path,
) -> None:
    synthetic_code = "948271"
    synthetic_email = "alice.synthetic@example.invalid"
    sensitive_query = f"Enter code {synthetic_code} for {synthetic_email}"
    expected_prefix = hashlib.sha256(sensitive_query.encode("utf-8")).hexdigest()[:12]

    store = element_store.ElementStore(tmp_path / "f3_elements.db")
    scheduler = PoolScheduler(tmp_path / "f3_pool.db")
    try:
        bridge = NativeBridge(allowed_origins=("http://127.0.0.1:8000",))
        router = modality_router.CulModalityRouter(
            store,
            bridge,
            scheduler,
            dom_handler=lambda query, app_origin, route_pattern, viewport_hash, params: {
                "ok": True,
                "handled_by": "dom",
            },
        )
        ok_res = router.route(
            sensitive_query,
            app_origin="http://127.0.0.1:8000",
            route_pattern="/verify",
            viewport_hash="vp-f3",
            action="type",
        )
        assert ok_res.success is True

        with pytest.raises(Exception):
            router.route(
                sensitive_query,
                app_origin="https://blocked.example.invalid",
                route_pattern="/verify",
                viewport_hash="vp-f3",
                action="type",
            )
    finally:
        scheduler.close()
        store.close()

    ledger_path = ops_dir / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    raw_jsonl = ledger_path.read_text(encoding="utf-8")
    assert synthetic_code not in raw_jsonl
    assert synthetic_email not in raw_jsonl

    route_events = _events_for_action(ops_dir, "fractalpus.ghost_hands.modality_router", "route")
    assert any(
        (ev.get("detail") or {}).get("error_type") for ev in route_events
    ), f"expected denied/errored route event in {route_events}"
    assert any(
        ev.get("event_type") == "effective" for ev in route_events
    ), f"expected allowed effective route event in {route_events}"
    for ev in route_events:
        detail = ev.get("detail") or {}
        assert detail.get("query_len") == len(sensitive_query)
        assert detail.get("query_sha256_prefix") == expected_prefix


def test_finding4_autonomic_bootstrap_dry_run_emits_no_effective_credit(
    ops_dir: Path,
    tmp_path: Path,
) -> None:
    d_res = autonomic_bootstrap.dispatch_hands_desktop(
        app="notepad",
        actions=["inspect"],
        repo_root=tmp_path,
        dry_run=True,
    )
    assert d_res["ok"] is True
    assert d_res["dry_run"] is True
    _assert_invoked_no_effective(
        ops_dir,
        "fractalpus.ghost_hands.autonomic_bootstrap",
        action="dispatch_hands_desktop",
        expected_provenance="dry_run",
    )

    b_res = autonomic_bootstrap.dispatch_hands_browse(
        urls=["http://127.0.0.1:8000/"],
        repo_root=tmp_path,
        dry_run=True,
    )
    assert b_res["ok"] is True
    assert b_res["dry_run"] is True
    _assert_invoked_no_effective(
        ops_dir,
        "fractalpus.ghost_hands.autonomic_bootstrap",
        action="dispatch_hands_browse",
        expected_provenance="dry_run",
    )

    a_res = autonomic_bootstrap.dispatch_hands_act(
        goal="inspect desktop window",
        app="notepad",
        repo_root=tmp_path,
        dry_run=True,
    )
    assert a_res["ok"] is True
    assert a_res["dry_run"] is True
    _assert_invoked_no_effective(
        ops_dir,
        "fractalpus.ghost_hands.autonomic_bootstrap",
        action="dispatch_hands_act",
        expected_provenance="dry_run",
    )


class _StubGroundingCascade:
    def __init__(self, result: Any) -> None:
        self._result = result

    def ground(self, *_args: Any, **_kwargs: Any) -> Any:
        return self._result


@pytest.mark.parametrize(
    "case_name,receipt",
    [
        (
            "hit_false",
            grounding_cascade.GroundingReceipt(
                tier_used="tier_2_hosted_jev",
                latency_ms=1.0,
                hit=False,
                confidence=0.1,
            ),
        ),
        (
            "hit_true_no_coords",
            grounding_cascade.GroundingReceipt(
                tier_used="tier_2_hosted_jev",
                latency_ms=1.0,
                hit=True,
                confidence=0.9,
                bbox=None,
                center=None,
            ),
        ),
        ("none_receipt", None),
    ],
)
def test_finding5_choreographer_resolve_step_grounding_miss_no_credit(
    ops_dir: Path,
    tmp_path: Path,
    case_name: str,
    receipt: Any,
) -> None:
    orch = choreographer.MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / f"artifacts_{case_name}",
        grounding_cascade=_StubGroundingCascade(receipt),  # type: ignore[arg-type]
    )
    try:
        target = grounding_cascade.GroundingTarget(target_id=f"tgt-{case_name}")
        out = orch.resolve_step_grounding(target)
        assert out == receipt
    finally:
        orch.close()

    _assert_invoked_no_effective(
        ops_dir,
        "fractalpus.ghost_hands.choreographer",
        action="resolve_step_grounding",
        expected_after="grounded:miss",
    )


def test_finding5_choreographer_resolve_step_grounding_real_hit_effective(
    ops_dir: Path,
    tmp_path: Path,
) -> None:
    real_hit = grounding_cascade.GroundingReceipt(
        tier_used="tier_2_hosted_jev",
        latency_ms=2.0,
        hit=True,
        confidence=0.96,
        bbox=(10, 20, 40, 30),
        center=(30, 35),
    )
    orch = choreographer.MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / "artifacts_hit",
        grounding_cascade=_StubGroundingCascade(real_hit),  # type: ignore[arg-type]
    )
    try:
        target = grounding_cascade.GroundingTarget(target_id="tgt-hit")
        out = orch.resolve_step_grounding(target)
        assert out == real_hit
    finally:
        orch.close()

    eff = _assert_paired_effective(
        ops_dir,
        "fractalpus.ghost_hands.choreographer",
        action="resolve_step_grounding",
    )
    last_delta = (eff[-1]["detail"]["decision_effect"]["behavioral_delta"])
    assert last_delta["after"] == "grounded:tier_2_hosted_jev"


def _fetch_bloated_content_length(port: int, path: str) -> int:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        assert resp.status == 200
        raw_len = resp.getheader("Content-Length")
        assert raw_len is not None
        return int(raw_len)
    finally:
        conn.close()


@pytest.mark.parametrize(
    "probe_result",
    [
        RuntimeError("headroom probe failed"),
        {},
        {"ram_available_bytes": None},
        {"ram_available_bytes": 0},
    ],
)
def test_finding6_dogfood_loopback_size_mb_fails_closed_when_headroom_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    probe_result: Any,
) -> None:
    def _fake_probe() -> dict[str, Any]:
        if isinstance(probe_result, Exception):
            raise probe_result
        return dict(probe_result)

    monkeypatch.setattr(pool_scheduler, "probe_live_host_headroom", _fake_probe)
    srv = dogfood_loopback_server.DogfoodLoopbackServer()
    srv.start()
    try:
        content_len = _fetch_bloated_content_length(srv.port, "/bloated-dom?size_mb=1000000")
        max_expected_bytes = 128 * 1024 * 1024 + 4096
        assert 0 < content_len <= max_expected_bytes
    finally:
        srv.stop()


def test_finding6_dogfood_loopback_size_mb_clamps_default_and_invalid_to_small_headroom(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        pool_scheduler,
        "probe_live_host_headroom",
        lambda: {"ram_available_bytes": 20 * 1024 * 1024},
    )
    srv = dogfood_loopback_server.DogfoodLoopbackServer()
    srv.start()
    try:
        ceiling_bytes = 5 * 1024 * 1024
        for path in ("/bloated-dom", "/bloated-dom?size_mb=invalid", "/bloated-dom?size_mb=999"):
            content_len = _fetch_bloated_content_length(srv.port, path)
            assert ceiling_bytes <= content_len <= ceiling_bytes + 4096
    finally:
        srv.stop()


def test_finding7_element_store_record_failure_missing_vs_existing(
    ops_dir: Path,
    tmp_path: Path,
) -> None:
    store = element_store.ElementStore(tmp_path / "f7_elements.db")
    try:
        missing_count = store.record_failure(
            "http://127.0.0.1:8000",
            "/missing",
            "does_not_exist",
        )
        assert missing_count == 0
        miss_inv = _assert_invoked_no_effective(
            ops_dir,
            "fractalpus.ghost_hands.element_store",
            action="record_failure",
            expected_after="updated:0",
        )
        miss_detail = miss_inv[-1]["detail"]
        assert miss_detail.get("updated") == 0
        assert miss_detail.get("status") == "not_found"

        store.upsert(
            "http://127.0.0.1:8000",
            "/form",
            "existing_btn",
            role_tag="button",
            visible_text="Existing Button",
            viewport_hash="vp-f7",
            locator={"css": "#existing-btn"},
        )
        fail_count = store.record_failure(
            "http://127.0.0.1:8000",
            "/form",
            "existing_btn",
        )
        assert fail_count == 1
    finally:
        store.close()

    eff = _assert_paired_effective(
        ops_dir,
        "fractalpus.ghost_hands.element_store",
        action="record_failure",
    )
    eff_delta = eff[-1]["detail"]["decision_effect"]["behavioral_delta"]
    assert eff_delta["after"] == "fail_count:1"
