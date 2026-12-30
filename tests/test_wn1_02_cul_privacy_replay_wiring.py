"""Behavioral wiring tests for all WN1-02 CUL privacy, replay, scheduler, and visual organs.

Covers all 17 non-__init__ CUL organs plus fractalpus.ghost_hands and
fractalpus.ghost_hands.dogfood_fixtures package exports:
- Paired invoked + effective ledger events (execution_id match,
  provenance == "live_execution", decision_effect_state == "EFFECTIVE",
  operational_credit == 1.0, DecisionContractV1 default_on/identified_consumer)
- Invoked-only denial/violation/rejection paths (effective absent,
  operational_credit == 0.0, provenance == "live_execution")
- Fail-open resilience when record_organ_activation raises OSError
- Hard Privacy Rail containment (outside-git accepted; inside-git, traversal,
  UNC, and .cul-capture. inside-git rejected without secret leaks)
- Active scar cures (MODEL_SLUG_JEV_1_16_0 and SEMVER_3_0_0)
- Live consumption & exports of build_modal_bleed_spec and resolve_fixture_contract
- Zero invented caps (DEFAULT_SWARM_TABS, DEFAULT_MAX_PENDING, max_workers, headroom)
"""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, HTTPServer
import inspect
import io
import json
from pathlib import Path
import struct
import sys
import threading
from typing import Any
import zlib

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

try:
    from scripts.config_loader import MODEL_SLUG_JEV_1_16_0  # noqa: E402
except Exception:
    MODEL_SLUG_JEV_1_16_0 = "jev-1.16.0"
from scripts.org_vitals import SEMVER_3_0_0 as ORG_VITALS_SEMVER_3_0_0  # noqa: E402

import fractalpus.ghost_hands as cul_pkg  # noqa: E402
from fractalpus.ghost_hands import (  # noqa: E402
    dogfood_fixtures,
    native_bridge,
    native_probe,
    pool_scheduler,
    privacy_rail,
    real_browser_bridge,
    som_zoom_grounder,
    swarm_choreographer,
    tier_policy,
    trace_validator,
    visual_pr_gate,
    visual_qa_runner,
    web_swarm,
    zero_axtree_gauntlet,
)
from fractalpus.ghost_hands.dogfood_fixtures import (  # noqa: E402
    tk_form_grid,
    win32_modal_bleed,
    zero_uia_canvas,
)
from fractalpus.octopus_ledger import emitter as ledger_emitter  # noqa: E402
from fractalpus.octopus_ledger.emitter import read_ledger_events  # noqa: E402


@pytest.fixture
def ops_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ops = tmp_path / "ops"
    ops.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops))
    return ops


def _events_for(ops_dir: Path, organ_id: str, action: str) -> list[dict[str, Any]]:
    return [
        ev
        for ev in read_ledger_events(ops_dir=ops_dir)
        if ev.get("organ_id") == organ_id
        and isinstance(ev.get("detail"), dict)
        and ev["detail"].get("action") == action
    ]


def _make_tiny_png(width: int = 32, height: int = 32) -> bytes:
    """Create a valid minimal RGB PNG with a visible contrasting rectangle."""
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # filter type None
        for x in range(width):
            if 8 <= x <= 24 and 8 <= y <= 24:
                raw_rows.extend((220, 40, 40))
            else:
                raw_rows.extend((245, 245, 245))

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _assert_contract_and_effect(
    detail: dict[str, Any],
    *,
    organ_id: str,
    action: str,
    expect_effective: bool,
    expect_crash_count: int = 0,
) -> None:
    contract = detail.get("decision_contract")
    assert isinstance(contract, dict), (
        f"missing required decision_contract for {organ_id}:{action}: {detail}"
    )
    assert contract.get("schema_version") == "DecisionContractV1"
    assert contract.get("default_on") is True
    consumer = contract.get("identified_consumer")
    assert isinstance(consumer, str) and consumer.strip(), (
        f"empty identified_consumer for {organ_id}:{action}: {contract}"
    )

    effect = detail.get("decision_effect")
    assert isinstance(effect, dict), (
        f"missing required decision_effect for {organ_id}:{action}: {detail}"
    )
    assert effect.get("schema_version") == "DecisionEffectV1"
    expected_state = "EFFECTIVE" if expect_effective else "INVOKED"
    assert effect.get("claimed_state") == expected_state, (
        f"expected claimed_state={expected_state} for {organ_id}:{action}, got {effect}"
    )
    assert effect.get("crash_count") == expect_crash_count, (
        f"expected crash_count={expect_crash_count} for {organ_id}:{action}, got {effect}"
    )
    delta = effect.get("behavioral_delta")
    assert isinstance(delta, dict), (
        f"missing behavioral_delta for {organ_id}:{action}: {effect}"
    )
    assert delta.get("changed") is expect_effective


def _assert_paired_effective(
    events: list[dict[str, Any]],
    *,
    organ_id: str,
    action: str,
) -> None:
    invoked = [e for e in events if e.get("event_type") == "invoked"]
    effective = [e for e in events if e.get("event_type") == "effective"]
    assert invoked, f"expected invoked event for {organ_id}:{action}, got {events}"
    assert effective, f"expected effective event for {organ_id}:{action}, got {events}"

    inv_ids = [str(e.get("execution_id") or "") for e in invoked]
    eff_ids = [str(e.get("execution_id") or "") for e in effective]
    assert all(inv_ids), f"missing execution_id on invoked event for {organ_id}:{action}: {invoked}"
    assert all(eff_ids), f"missing execution_id on effective event for {organ_id}:{action}: {effective}"
    assert len(set(inv_ids)) == len(inv_ids), (
        f"duplicate invoked execution_id for {organ_id}:{action}: {inv_ids}"
    )
    assert len(set(eff_ids)) == len(eff_ids), (
        f"duplicate effective execution_id for {organ_id}:{action}: {eff_ids}"
    )
    assert set(inv_ids) == set(eff_ids), (
        f"mismatched invoked/effective execution_ids for {organ_id}:{action}: "
        f"inv={inv_ids}, eff={eff_ids}"
    )

    inv_by_exec = {str(e["execution_id"]): e for e in invoked}
    for eff in effective:
        exec_id = str(eff["execution_id"])
        inv = inv_by_exec[exec_id]
        assert eff.get("provenance") == "live_execution"
        assert inv.get("provenance") == "live_execution"
        eff_detail = eff.get("detail") or {}
        inv_detail = inv.get("detail") or {}
        assert eff_detail.get("decision_effect_state") == "EFFECTIVE"
        assert eff_detail.get("operational_credit") == 1.0
        _assert_contract_and_effect(
            eff_detail,
            organ_id=organ_id,
            action=action,
            expect_effective=True,
            expect_crash_count=0,
        )
        _assert_contract_and_effect(
            inv_detail,
            organ_id=organ_id,
            action=action,
            expect_effective=True,
            expect_crash_count=0,
        )


def _assert_invoked_only(
    events: list[dict[str, Any]],
    *,
    organ_id: str,
    action: str,
    expect_crash_count: int = 0,
) -> None:
    invoked = [e for e in events if e.get("event_type") == "invoked"]
    effective = [e for e in events if e.get("event_type") == "effective"]
    assert invoked, f"expected invoked event for {organ_id}:{action}, got {events}"
    assert not effective, f"expected NO effective event for {organ_id}:{action}, got {effective}"
    inv_ids = [str(e.get("execution_id") or "") for e in invoked]
    assert all(inv_ids), f"missing execution_id on invoked event for {organ_id}:{action}: {invoked}"
    assert len(set(inv_ids)) == len(inv_ids), (
        f"duplicate invoked execution_id for {organ_id}:{action}: {inv_ids}"
    )
    for inv in invoked:
        assert inv.get("provenance") == "live_execution"
        detail = inv.get("detail") or {}
        assert detail.get("operational_credit") == 0.0
        _assert_contract_and_effect(
            detail,
            organ_id=organ_id,
            action=action,
            expect_effective=False,
            expect_crash_count=expect_crash_count,
        )


# ---------------------------------------------------------------------------
# Lane A: privacy_rail, native_bridge, native_probe, dogfood_fixtures, cul.__init__
# ---------------------------------------------------------------------------


def test_lane_a_privacy_rail_wiring_and_containment(
    ops_dir: Path, tmp_path: Path
) -> None:
    organ = "fractalpus.ghost_hands.privacy_rail"
    private_dir = tmp_path / "private_captures"
    validated_dir = privacy_rail.validate_private_output_dir(private_dir, create=True)
    assert validated_dir.is_dir()
    _assert_paired_effective(
        _events_for(ops_dir, organ, "validate_private_output_dir"),
        organ_id=organ,
        action="validate_private_output_dir",
    )

    cap_path = validated_dir / "wn1_02_sample.png"
    validated_cap = privacy_rail.validate_private_capture_path(cap_path)
    assert validated_cap.parent == validated_dir
    _assert_paired_effective(
        _events_for(ops_dir, organ, "validate_private_capture_path"),
        organ_id=organ,
        action="validate_private_capture_path",
    )

    # Containment rejections: inside-git, traversal, UNC, and .cul-capture. inside git.
    secret_marker = "SECRET_TOKEN_WN1_02_DO_NOT_LEAK"
    bad_paths = [
        _REPO_ROOT / "captures_forbidden",
        _REPO_ROOT / f"leak_{secret_marker}.cul-capture.png",
        Path("relative/../traversal_dir"),
        Path(r"\\unc-server\share\capture.png"),
    ]
    for idx, bad_path in enumerate(bad_paths):
        bad_ops = tmp_path / f"ops_privacy_bad_{idx}"
        bad_ops.mkdir(parents=True, exist_ok=True)
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("FRACTALPUS_OPS_DIR", str(bad_ops))
            with pytest.raises(privacy_rail.PrivatePathViolationError):
                privacy_rail.validate_private_capture_path(bad_path)
        events = _events_for(bad_ops, organ, "validate_private_capture_path")
        _assert_invoked_only(
            events,
            organ_id=organ,
            action="validate_private_capture_path",
        )
        serialized = json.dumps(events)
        assert secret_marker not in serialized


def test_lane_a_native_bridge_wiring(ops_dir: Path, tmp_path: Path) -> None:
    organ = "fractalpus.ghost_hands.native_bridge"
    payload = {"op": "ping", "seq": 1}
    frame = native_bridge.encode_frame(payload)
    assert isinstance(frame, bytes) and frame
    _assert_paired_effective(
        _events_for(ops_dir, organ, "encode_frame"),
        organ_id=organ,
        action="encode_frame",
    )

    decoded = native_bridge.decode_frame(io.BytesIO(frame))
    assert decoded == payload
    _assert_paired_effective(
        _events_for(ops_dir, organ, "decode_frame"),
        organ_id=organ,
        action="decode_frame",
    )

    err_ops = tmp_path / "ops_bridge_err"
    err_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(err_ops))
        with pytest.raises(ValueError):
            native_bridge.encode_frame(payload, max_msg_bytes=0)
    _assert_invoked_only(
        _events_for(err_ops, organ, "encode_frame"),
        organ_id=organ,
        action="encode_frame",
    )


def test_lane_a_native_probe_wiring(ops_dir: Path, tmp_path: Path) -> None:
    organ = "fractalpus.ghost_hands.native_probe"
    rt = native_probe.probe_native_bridge_roundtrip()
    assert rt.get("passed") is True
    _assert_paired_effective(
        _events_for(ops_dir, organ, "probe_native_bridge_roundtrip"),
        organ_id=organ,
        action="probe_native_bridge_roundtrip",
    )

    skip_ops = tmp_path / "ops_probe_skip"
    skip_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(skip_ops))
        dxgi = native_probe.probe_rust_dxgi_ghost_hands(skip_ghost_hands_bin=True)
    assert dxgi.get("available") is False
    _assert_invoked_only(
        _events_for(skip_ops, organ, "probe_rust_dxgi_ghost_hands"),
        organ_id=organ,
        action="probe_rust_dxgi_ghost_hands",
    )


def test_lane_a_dogfood_fixtures_and_exports_wiring(
    ops_dir: Path, tmp_path: Path
) -> None:
    # Package exports from fractalpus.ghost_hands
    assert hasattr(cul_pkg, "build_modal_bleed_spec")
    assert callable(cul_pkg.build_modal_bleed_spec)
    assert hasattr(cul_pkg, "resolve_fixture_contract")
    assert callable(cul_pkg.resolve_fixture_contract)

    # 1. win32_modal_bleed
    bleed_organ = "fractalpus.ghost_hands.dogfood_fixtures.win32_modal_bleed"
    spec = win32_modal_bleed.build_modal_bleed_spec("dual")
    assert spec.get("mode") == "dual"
    _assert_paired_effective(
        _events_for(ops_dir, bleed_organ, "build_modal_bleed_spec"),
        organ_id=bleed_organ,
        action="build_modal_bleed_spec",
    )
    bad_bleed_ops = tmp_path / "ops_bleed_bad"
    bad_bleed_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(bad_bleed_ops))
        with pytest.raises(ValueError):
            win32_modal_bleed.build_modal_bleed_spec("invalid_mode")
    _assert_invoked_only(
        _events_for(bad_bleed_ops, bleed_organ, "build_modal_bleed_spec"),
        organ_id=bleed_organ,
        action="build_modal_bleed_spec",
    )

    # 2. tk_form_grid
    tk_organ = "fractalpus.ghost_hands.dogfood_fixtures.tk_form_grid"
    state = tk_form_grid.build_default_state("wn1_02_form_title")
    assert isinstance(state, dict) and state.get("title") == "wn1_02_form_title"
    _assert_paired_effective(
        _events_for(ops_dir, tk_organ, "build_default_state"),
        organ_id=tk_organ,
        action="build_default_state",
    )
    bad_tk_ops = tmp_path / "ops_tk_bad"
    bad_tk_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(bad_tk_ops))
        tk_form_grid.build_default_state("   ")
    _assert_invoked_only(
        _events_for(bad_tk_ops, tk_organ, "build_default_state"),
        organ_id=tk_organ,
        action="build_default_state",
    )

    # 3. zero_uia_canvas
    canvas_organ = "fractalpus.ghost_hands.dogfood_fixtures.zero_uia_canvas"
    targets = list(zero_uia_canvas.DEFAULT_TARGETS)
    assert targets
    first = targets[0]
    cx = (float(first["x1"]) + float(first["x2"])) / 2.0
    cy = (float(first["y1"]) + float(first["y2"])) / 2.0
    hit_id = zero_uia_canvas.hit_test_target(targets, cx, cy)
    assert hit_id == first["id"]
    _assert_paired_effective(
        _events_for(ops_dir, canvas_organ, "hit_test_target"),
        organ_id=canvas_organ,
        action="hit_test_target",
    )
    miss_ops = tmp_path / "ops_canvas_miss"
    miss_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(miss_ops))
        miss_id = zero_uia_canvas.hit_test_target(targets, -9999.0, -9999.0)
    assert miss_id is None
    _assert_invoked_only(
        _events_for(miss_ops, canvas_organ, "hit_test_target"),
        organ_id=canvas_organ,
        action="hit_test_target",
    )

    # 4. dogfood_fixtures.__init__ (resolve_fixture_contract + assert_safe_non_msix)
    pkg_organ = "fractalpus.ghost_hands.dogfood_fixtures"
    resolved = dogfood_fixtures.resolve_fixture_contract("win32_modal_bleed", mode="modal")
    assert isinstance(resolved, dict) and resolved
    _assert_paired_effective(
        _events_for(ops_dir, pkg_organ, "resolve_fixture_contract"),
        organ_id=pkg_organ,
        action="resolve_fixture_contract",
    )
    bad_fix_ops = tmp_path / "ops_fix_bad"
    bad_fix_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(bad_fix_ops))
        with pytest.raises(KeyError):
            dogfood_fixtures.resolve_fixture_contract("unknown_fixture_wn1_02")
    _assert_invoked_only(
        _events_for(bad_fix_ops, pkg_organ, "resolve_fixture_contract"),
        organ_id=pkg_organ,
        action="resolve_fixture_contract",
    )

    bad_msix_ops = tmp_path / "ops_msix_bad"
    bad_msix_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(bad_msix_ops))
        with pytest.raises(ValueError):
            dogfood_fixtures.assert_safe_non_msix("notepad.exe")
    _assert_invoked_only(
        _events_for(bad_msix_ops, pkg_organ, "assert_safe_non_msix"),
        organ_id=pkg_organ,
        action="assert_safe_non_msix",
    )


# ---------------------------------------------------------------------------
# Lane B: pool_scheduler, tier_policy, swarm_choreographer, web_swarm, real_browser_bridge
# ---------------------------------------------------------------------------


def test_lane_b_pool_scheduler_wiring(ops_dir: Path, tmp_path: Path) -> None:
    organ = "fractalpus.ghost_hands.pool_scheduler"
    slots = pool_scheduler.compute_headroom_slots()
    assert isinstance(slots, int) and slots >= 1
    _assert_paired_effective(
        _events_for(ops_dir, organ, "compute_headroom_slots"),
        organ_id=organ,
        action="compute_headroom_slots",
    )

    sched = pool_scheduler.PoolScheduler(tmp_path / "pool.sqlite")
    try:
        res = sched.execute(
            worker_id="wn1_02_worker",
            app_origin="https://example.test",
            tier=0,
            fn=lambda: "ok",
        )
        assert res == "ok"
        _assert_paired_effective(
            _events_for(ops_dir, organ, "execute"),
            organ_id=organ,
            action="execute",
        )
    finally:
        sched.close()

    # Kill-switch denial -> invoked-only
    ks_ops = tmp_path / "ops_pool_ks"
    ks_ops.mkdir(parents=True, exist_ok=True)
    ks_sched = pool_scheduler.PoolScheduler(
        tmp_path / "pool_ks.sqlite",
        kill_switch=lambda: True,
    )
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("FRACTALPUS_OPS_DIR", str(ks_ops))
            with pytest.raises(Exception):
                ks_sched.execute(
                    worker_id="wn1_02_worker_ks",
                    app_origin="https://example.test",
                    tier=0,
                    fn=lambda: "never",
                )
    finally:
        ks_sched.close()
    _assert_invoked_only(
        _events_for(ks_ops, organ, "execute"),
        organ_id=organ,
        action="execute",
        expect_crash_count=1,
    )


def test_lane_b_tier_policy_wiring(ops_dir: Path, tmp_path: Path) -> None:
    organ = "fractalpus.ghost_hands.tier_policy"
    policy = tier_policy.TierPolicy()
    decision = policy.evaluate("read_dom", target="wn1_02_page")
    assert decision.allowed is True
    _assert_paired_effective(
        _events_for(ops_dir, organ, "evaluate_policy"),
        organ_id=organ,
        action="evaluate_policy",
    )

    deny_ops = tmp_path / "ops_policy_deny"
    deny_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(deny_ops))
        denied = policy.evaluate("submit_payment", target="checkout_page")
    assert denied.allowed is False
    _assert_invoked_only(
        _events_for(deny_ops, organ, "evaluate_policy"),
        organ_id=organ,
        action="evaluate_policy",
    )

    clean_headers = tier_policy.validate_unauthenticated_headers({"Accept": "text/html"})
    assert "Accept" in clean_headers
    _assert_paired_effective(
        _events_for(ops_dir, organ, "validate_unauthenticated_headers"),
        organ_id=organ,
        action="validate_unauthenticated_headers",
    )

    auth_ops = tmp_path / "ops_policy_auth"
    auth_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(auth_ops))
        with pytest.raises(tier_policy.AuthCredentialRejectedError):
            tier_policy.validate_unauthenticated_headers(
                {"Authorization": "Bearer TOP_SECRET_TOKEN"}
            )
    _assert_invoked_only(
        _events_for(auth_ops, organ, "validate_unauthenticated_headers"),
        organ_id=organ,
        action="validate_unauthenticated_headers",
    )


def test_lane_b_swarm_choreographer_wiring(ops_dir: Path, tmp_path: Path) -> None:
    organ = "fractalpus.ghost_hands.swarm_choreographer"
    surface = swarm_choreographer.SurfaceSpec(
        surface_kind="browser_tab_group",
        surface_id="wn1_02_tab_group",
        app_origin="https://example.test",
    )
    graph = swarm_choreographer.ChoreographyGraph()
    graph.add_node(
        swarm_choreographer.ChoreographyNode(
            node_id="n1",
            lane_id="lane_a",
            surface=surface,
            action=lambda ctx: "step1",
        )
    )
    graph.add_node(
        swarm_choreographer.ChoreographyNode(
            node_id="n2",
            lane_id="lane_a",
            surface=surface,
            action=lambda ctx: "step2",
            depends_on=("n1",),
        )
    )
    order = graph.validate()
    assert "n1" in order and "n2" in order
    _assert_paired_effective(
        _events_for(ops_dir, organ, "graph_validate"),
        organ_id=organ,
        action="graph_validate",
    )

    # Cycle rejection -> invoked-only
    cyc_ops = tmp_path / "ops_choreo_cyc"
    cyc_ops.mkdir(parents=True, exist_ok=True)
    bad_graph = swarm_choreographer.ChoreographyGraph()
    bad_graph.add_node(
        swarm_choreographer.ChoreographyNode(
            node_id="c1",
            lane_id="lane_a",
            surface=surface,
            action=lambda ctx: None,
            depends_on=("c1",),
        )
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(cyc_ops))
        with pytest.raises(swarm_choreographer.ChoreographyCycleError):
            bad_graph.validate()
    _assert_invoked_only(
        _events_for(cyc_ops, organ, "graph_validate"),
        organ_id=organ,
        action="graph_validate",
    )


def test_lane_b_web_swarm_wiring(ops_dir: Path, tmp_path: Path) -> None:
    organ = "fractalpus.ghost_hands.web_swarm"
    report = web_swarm.WebSwarmReport(
        mode="persistent_profile",
        honesty_label="unit_verified",
        tabs_requested=1,
        tabs_succeeded=1,
        tabs_handoff_required=0,
        tabs_failed=0,
        max_tabs=4,
        max_per_domain=3,
        parallel_elapsed_s=0.1,
        serial_elapsed_s=0.1,
        serial_mode="single",
        wall_clock_speedup_x=1.0,
        focus_theft_events=0,
        before_hwnd=None,
        after_hwnd=None,
        results=(),
    )
    md = web_swarm.render_web_swarm_markdown(report)
    assert isinstance(md, str) and md.strip()
    _assert_paired_effective(
        _events_for(ops_dir, organ, "render_web_swarm_markdown"),
        organ_id=organ,
        action="render_web_swarm_markdown",
    )

    # Empty task list emits invoked-only for run_tasks_with_max_tabs
    empty_ops = tmp_path / "ops_webswarm_empty"
    empty_ops.mkdir(parents=True, exist_ok=True)
    orch = web_swarm.WebSwarmOrchestrator()
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(empty_ops))
        empty_report = asyncio.run(orch.run_tasks_async([]))
    assert empty_report.tabs_succeeded == 0
    _assert_invoked_only(
        _events_for(empty_ops, organ, "run_tasks_with_max_tabs"),
        organ_id=organ,
        action="run_tasks_with_max_tabs",
    )


def test_lane_b_real_browser_bridge_wiring(ops_dir: Path, tmp_path: Path) -> None:
    organ = "fractalpus.ghost_hands.real_browser_bridge"

    # Spin up a tiny loopback HTTP server serving /json/version for live discovery
    class _CDPHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/json/version":
                body = json.dumps(
                    {
                        "Browser": "Chrome/120.0",
                        "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.server.server_port}/devtools/browser/test",
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _CDPHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        endpoints = real_browser_bridge.discover_local_cdp_endpoints(
            ports=(port,),
            user_data_dirs=(),
            timeout=1.0,
        )
        assert endpoints
        _assert_paired_effective(
            _events_for(ops_dir, organ, "discover_local_cdp_endpoints"),
            organ_id=organ,
            action="discover_local_cdp_endpoints",
        )
    finally:
        server.shutdown()
        server.server_close()

    # Opt-in denial -> invoked-only
    deny_ops = tmp_path / "ops_browser_deny"
    deny_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(deny_ops))
        with pytest.raises(real_browser_bridge.PermissionDeniedError):
            real_browser_bridge.attach_user_browser(allow_live_browser_attach=False)
    _assert_invoked_only(
        _events_for(deny_ops, organ, "attach_user_browser"),
        organ_id=organ,
        action="attach_user_browser",
    )


# ---------------------------------------------------------------------------
# Lane C: visual_pr_gate, visual_qa_runner, trace_validator, som_zoom_grounder, zero_axtree_gauntlet
# ---------------------------------------------------------------------------


def test_lane_c_visual_pr_gate_wiring(ops_dir: Path, tmp_path: Path) -> None:
    organ = "fractalpus.ghost_hands.visual_pr_gate"
    valid_svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><rect width="50" height="50"/></svg>'
    ok, findings = visual_pr_gate.check_svg_structural_invariants(valid_svg)
    assert ok is True
    assert not findings
    _assert_paired_effective(
        _events_for(ops_dir, organ, "check_svg_structural_invariants"),
        organ_id=organ,
        action="check_svg_structural_invariants",
    )

    bad_ops = tmp_path / "ops_svg_bad"
    bad_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(bad_ops))
        bad_ok, bad_findings = visual_pr_gate.check_svg_structural_invariants("")
    assert bad_ok is False
    assert bad_findings
    _assert_invoked_only(
        _events_for(bad_ops, organ, "check_svg_structural_invariants"),
        organ_id=organ,
        action="check_svg_structural_invariants",
    )

    html = "<html><body><h1>WN1-02</h1></body></html>"
    diff_ok, diff_findings = visual_pr_gate.diff_html_snapshots(html, html)
    assert diff_ok is True
    assert not diff_findings
    _assert_paired_effective(
        _events_for(ops_dir, organ, "diff_html_snapshots"),
        organ_id=organ,
        action="diff_html_snapshots",
    )


def test_lane_c_visual_qa_runner_wiring(ops_dir: Path, tmp_path: Path) -> None:
    organ = "fractalpus.ghost_hands.visual_qa_runner"
    cap_root = tmp_path / "qa_captures"
    cap_root.mkdir(parents=True, exist_ok=True)
    cap_file = cap_root / "wn1_02_qa_target.jpg"
    cap_file.write_bytes(b"\xff\xd8\xff\xd9")

    validated = visual_qa_runner.validate_private_capture_path(cap_file)
    assert validated == cap_file.resolve()
    _assert_paired_effective(
        _events_for(ops_dir, organ, "validate_private_capture_path"),
        organ_id=organ,
        action="validate_private_capture_path",
    )

    meta_path, meta = visual_qa_runner.write_capture_metadata(
        cap_file,
        capture_root=cap_root,
    )
    assert meta_path.is_file()
    assert isinstance(meta, dict)
    _assert_paired_effective(
        _events_for(ops_dir, organ, "write_capture_metadata"),
        organ_id=organ,
        action="write_capture_metadata",
    )

    ring_res = visual_qa_runner.enforce_capture_ring_buffer(cap_root)
    assert isinstance(ring_res, dict)
    _assert_paired_effective(
        _events_for(ops_dir, organ, "enforce_capture_ring_buffer"),
        organ_id=organ,
        action="enforce_capture_ring_buffer",
    )

    bad_ops = tmp_path / "ops_qa_bad"
    bad_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(bad_ops))
        with pytest.raises(visual_qa_runner.CaptureContainmentError):
            visual_qa_runner.validate_private_capture_path(_REPO_ROOT / "inside_git.jpg")
    _assert_invoked_only(
        _events_for(bad_ops, organ, "validate_private_capture_path"),
        organ_id=organ,
        action="validate_private_capture_path",
    )


def test_lane_c_trace_validator_wiring(ops_dir: Path, tmp_path: Path) -> None:
    organ = "fractalpus.ghost_hands.trace_validator"
    ndjson = trace_validator.serialize_trace_v1([])
    assert ndjson == ""
    _assert_paired_effective(
        _events_for(ops_dir, organ, "serialize_trace_v1"),
        organ_id=organ,
        action="serialize_trace_v1",
    )

    bad_ops = tmp_path / "ops_trace_bad"
    bad_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(bad_ops))
        val_res = trace_validator.validate_trace_v1("not-valid-json\n")
    assert val_res.get("valid") is False
    _assert_invoked_only(
        _events_for(bad_ops, organ, "validate_trace_v1"),
        organ_id=organ,
        action="validate_trace_v1",
    )


def test_lane_c_som_zoom_grounder_wiring(ops_dir: Path, tmp_path: Path) -> None:
    organ = "fractalpus.ghost_hands.som_zoom_grounder"
    crop = som_zoom_grounder.compute_zoom_crop_bbox((100, 100, 80, 40), (1280, 720))
    assert crop[2] > 0 and crop[3] > 0
    _assert_paired_effective(
        _events_for(ops_dir, organ, "compute_zoom_crop_bbox"),
        organ_id=organ,
        action="compute_zoom_crop_bbox",
    )

    bad_ops = tmp_path / "ops_som_bad"
    bad_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(bad_ops))
        som_zoom_grounder.compute_zoom_crop_bbox((10, 10, 0, 0), (1280, 720))
    _assert_invoked_only(
        _events_for(bad_ops, organ, "compute_zoom_crop_bbox"),
        organ_id=organ,
        action="compute_zoom_crop_bbox",
    )


def test_lane_c_zero_axtree_gauntlet_wiring(ops_dir: Path, tmp_path: Path) -> None:
    organ = "fractalpus.ghost_hands.zero_axtree_gauntlet"
    art_dir = tmp_path / "gauntlet_artifacts"
    art_dir.mkdir(parents=True, exist_ok=True)
    resolved = zero_axtree_gauntlet.assert_private_artifacts_dir(art_dir)
    assert resolved == art_dir.resolve()
    _assert_paired_effective(
        _events_for(ops_dir, organ, "assert_private_artifacts_dir"),
        organ_id=organ,
        action="assert_private_artifacts_dir",
    )

    bad_ops = tmp_path / "ops_gauntlet_bad"
    bad_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(bad_ops))
        with pytest.raises(ValueError):
            zero_axtree_gauntlet.assert_private_artifacts_dir(_REPO_ROOT / "bad_artifacts")
    _assert_invoked_only(
        _events_for(bad_ops, organ, "assert_private_artifacts_dir"),
        organ_id=organ,
        action="assert_private_artifacts_dir",
    )


# ---------------------------------------------------------------------------
# Cross-cutting: Fail-open resilience, Active scar cures, Zero invented caps
# ---------------------------------------------------------------------------


def test_fail_open_resilience_across_lanes(
    ops_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise OSError("simulated ledger failure")

    monkeypatch.setattr(ledger_emitter, "record_organ_activation", _boom)

    # Lane A
    out_dir = privacy_rail.validate_private_output_dir(tmp_path / "fo_priv", create=True)
    assert out_dir.is_dir()
    spec = win32_modal_bleed.build_modal_bleed_spec("dual")
    assert spec.get("mode") == "dual"

    # Lane B
    slots = pool_scheduler.compute_headroom_slots()
    assert isinstance(slots, int) and slots >= 1
    decision = tier_policy.TierPolicy().evaluate("read_dom", target="wn1_02_fo")
    assert decision.allowed is True

    # Lane C
    ndjson = trace_validator.serialize_trace_v1([])
    assert ndjson == ""
    crop = som_zoom_grounder.compute_zoom_crop_bbox((50, 50, 60, 30), (800, 600))
    assert crop[2] > 0 and crop[3] > 0


def test_active_scar_cures_and_zero_invented_caps() -> None:
    # Active scar cures
    assert pool_scheduler.JEV_MODEL_NAME == pool_scheduler.MODEL_SLUG_JEV_1_16_0
    assert pool_scheduler.JEV_MODEL_NAME == MODEL_SLUG_JEV_1_16_0
    assert visual_pr_gate.SEMVER_3_0_0 == "3.0.0"
    assert visual_pr_gate.SEMVER_3_0_0 == ORG_VITALS_SEMVER_3_0_0

    # Zero invented caps
    assert web_swarm.DEFAULT_SWARM_TABS is None
    assert native_bridge.DEFAULT_MAX_PENDING is None
    choreo_sig = inspect.signature(swarm_choreographer.SwarmChoreographer.__init__)
    assert choreo_sig.parameters["max_workers"].default is None
    headroom_slots = pool_scheduler.compute_headroom_slots()
    assert isinstance(headroom_slots, int) and headroom_slots >= 1


# ---------------------------------------------------------------------------
# P1 #9 Hardening Regressions: Redaction, Surrogates, Deep-Copy, Fencing,
# Failed-Close Retention, Nonempty Trace Roundtrip, Gauntlet Execution Mode
# ---------------------------------------------------------------------------


def test_p1_sentinel_redaction_across_visual_qa_som_and_fixtures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. visual_qa_runner.validate_private_capture_path: CLIENT_CANARY.cul-capture.png
    vqa_ops = tmp_path / "ops_vqa_canary"
    vqa_ops.mkdir(parents=True, exist_ok=True)
    canary_filename = "CLIENT_CANARY.cul-capture.png"
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(vqa_ops))
        with pytest.raises(visual_qa_runner.CaptureContainmentError):
            visual_qa_runner.validate_private_capture_path(_REPO_ROOT / canary_filename)
    vqa_events = _events_for(
        vqa_ops, "fractalpus.ghost_hands.visual_qa_runner", "validate_private_capture_path"
    )
    _assert_invoked_only(
        vqa_events,
        organ_id="fractalpus.ghost_hands.visual_qa_runner",
        action="validate_private_capture_path",
    )
    assert canary_filename not in json.dumps(vqa_events)
    assert "CLIENT_CANARY" not in json.dumps(vqa_events)

    # 2. som_zoom_grounder.SomZoomGrounder.ground: secret grounding query
    som_ops = tmp_path / "ops_som_canary"
    som_ops.mkdir(parents=True, exist_ok=True)
    secret_query = "SECRET_GROUNDING_QUERY_CANARY_WN1_02"
    tiny_png = _make_tiny_png()
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(som_ops))
        grounder = som_zoom_grounder.SomZoomGrounder(force_stdlib=True)
        grounder.ground(tiny_png, query=secret_query, use_hosted_jev=False)
    som_all_events = read_ledger_events(ops_dir=som_ops)
    assert som_all_events
    assert secret_query not in json.dumps(som_all_events)

    # 3. dogfood_fixtures.assert_safe_non_msix & launch_fixture_command: rejected exe paths
    msix_ops = tmp_path / "ops_msix_canary"
    msix_ops.mkdir(parents=True, exist_ok=True)
    secret_exe_marker = "SECRET_EXE_PATH_CANARY_WN1_02"
    bad_exe = rf"C:\Program Files\WindowsApps\{secret_exe_marker}\app.exe"
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(msix_ops))
        with pytest.raises(ValueError):
            dogfood_fixtures.assert_safe_non_msix(bad_exe)
    msix_events = _events_for(
        msix_ops, "fractalpus.ghost_hands.dogfood_fixtures", "assert_safe_non_msix"
    )
    _assert_invoked_only(
        msix_events,
        organ_id="fractalpus.ghost_hands.dogfood_fixtures",
        action="assert_safe_non_msix",
    )
    assert secret_exe_marker not in json.dumps(msix_events)

    launch_ops = tmp_path / "ops_launch_canary"
    launch_ops.mkdir(parents=True, exist_ok=True)
    secret_launch_marker = "SECRET_LAUNCH_EXE_CANARY_WN1_02"
    monkeypatch.setitem(
        dogfood_fixtures.FIXTURE_SPECS,
        "canary_unsafe_fixture",
        {
            "executable": rf"C:\Program Files\WindowsApps\{secret_launch_marker}\app.exe",
            "args": [],
            "uia_profile": "none",
        },
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(launch_ops))
        with pytest.raises(ValueError):
            dogfood_fixtures.launch_fixture_command("canary_unsafe_fixture")
    launch_events = _events_for(
        launch_ops, "fractalpus.ghost_hands.dogfood_fixtures", "launch_fixture_command"
    )
    _assert_invoked_only(
        launch_events,
        organ_id="fractalpus.ghost_hands.dogfood_fixtures",
        action="launch_fixture_command",
    )
    assert secret_launch_marker not in json.dumps(launch_events)


def test_p1_visual_qa_surrogate_path_raises_containment_error(tmp_path: Path) -> None:
    surr_ops = tmp_path / "ops_vqa_surrogate"
    surr_ops.mkdir(parents=True, exist_ok=True)
    surrogate_path = "bad_capture_\udcff.jpg"
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(surr_ops))
        with pytest.raises(visual_qa_runner.CaptureContainmentError):
            visual_qa_runner.validate_private_capture_path(surrogate_path)
    events = _events_for(
        surr_ops, "fractalpus.ghost_hands.visual_qa_runner", "validate_private_capture_path"
    )
    _assert_invoked_only(
        events,
        organ_id="fractalpus.ghost_hands.visual_qa_runner",
        action="validate_private_capture_path",
    )


def test_p1_fixture_contract_deep_copy_isolation(ops_dir: Path) -> None:
    first = dogfood_fixtures.resolve_fixture_contract("zero_uia_canvas")
    first["args"].append("--corrupted-arg")
    first["canvas_targets"][0]["id"] = "CORRUPTED_TARGET_ID"

    second = dogfood_fixtures.resolve_fixture_contract("zero_uia_canvas")
    assert "--corrupted-arg" not in second["args"]
    assert second["canvas_targets"][0]["id"] != "CORRUPTED_TARGET_ID"

    argv = dogfood_fixtures.launch_fixture_command("zero_uia_canvas")
    assert "--corrupted-arg" not in argv
    _assert_paired_effective(
        _events_for(ops_dir, "fractalpus.ghost_hands.dogfood_fixtures", "launch_fixture_command"),
        organ_id="fractalpus.ghost_hands.dogfood_fixtures",
        action="launch_fixture_command",
    )


def test_p1_pool_scheduler_release_lease_double_and_stale_fencing(tmp_path: Path) -> None:
    organ = "fractalpus.ghost_hands.pool_scheduler"
    sched = pool_scheduler.PoolScheduler(tmp_path / "pool_fencing.sqlite")
    try:
        # 1st release -> paired invoked + effective
        rel1_ops = tmp_path / "ops_rel1"
        rel1_ops.mkdir(parents=True, exist_ok=True)
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("FRACTALPUS_OPS_DIR", str(rel1_ops))
            lease = sched.acquire_lease("w_fence", "https://example.test", tier=0)
            sched.release_lease(lease)
        _assert_paired_effective(
            _events_for(rel1_ops, organ, "release_lease"),
            organ_id=organ,
            action="release_lease",
        )

        # 2nd release (double-release) -> invoked-only, operational_credit == 0.0
        rel2_ops = tmp_path / "ops_rel2"
        rel2_ops.mkdir(parents=True, exist_ok=True)
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("FRACTALPUS_OPS_DIR", str(rel2_ops))
            sched.release_lease(lease)
        _assert_invoked_only(
            _events_for(rel2_ops, organ, "release_lease"),
            organ_id=organ,
            action="release_lease",
        )

        # Stale fencing token -> invoked-only, operational_credit == 0.0
        stale_ops = tmp_path / "ops_stale"
        stale_ops.mkdir(parents=True, exist_ok=True)
        lease2 = sched.acquire_lease("w_fence_2", "https://example.test", tier=0)
        stale_lease = pool_scheduler.TierLease(
            lease_id=lease2.lease_id,
            worker_id=lease2.worker_id,
            app_origin=lease2.app_origin,
            tier=lease2.tier,
            fencing_token=lease2.fencing_token + 999,
            acquired_at=lease2.acquired_at,
            expires_at=lease2.expires_at,
        )
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("FRACTALPUS_OPS_DIR", str(stale_ops))
            sched.release_lease(stale_lease)
        _assert_invoked_only(
            _events_for(stale_ops, organ, "release_lease"),
            organ_id=organ,
            action="release_lease",
        )
        sched.release_lease(lease2)
    finally:
        sched.close()


def test_p1_real_browser_bridge_close_swarm_tabs_failed_retention_and_credit(
    tmp_path: Path,
) -> None:
    organ = "fractalpus.ghost_hands.real_browser_bridge"

    class _FakeCloseTransport:
        def __init__(self) -> None:
            self.fail_close = True

        async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
            method = str(payload.get("method") or "")
            cmd_id = payload.get("id", 1)
            if method == "Target.createTarget":
                return {"id": cmd_id, "result": {"targetId": "swarm-target-retry-1"}}
            if method == "Target.attachToTarget":
                return {"id": cmd_id, "result": {"sessionId": "swarm-session-retry-1"}}
            if method == "Browser.getWindowForTarget":
                return {"id": cmd_id, "result": {"windowId": 42}}
            if method == "Browser.setWindowBounds":
                return {"id": cmd_id, "result": {}}
            if method == "Target.closeTarget":
                if self.fail_close:
                    raise RuntimeError("simulated closeTarget failure")
                return {"id": cmd_id, "result": {"success": True}}
            return {"id": cmd_id, "result": {}}

    transport = _FakeCloseTransport()
    endpoint = real_browser_bridge.DiscoveredCDPEndpoint(
        port=9222,
        http_url="http://127.0.0.1:9222",
        browser_ws_url="ws://127.0.0.1:9222/devtools/browser/test",
        browser_name="Chrome/120.0",
        user_data_dir="",
    )
    session = real_browser_bridge.UserBrowserSession(
        endpoint=endpoint,
        initial_user_target_ids=("user-tab-1",),
        transport=transport,
    )

    async def _run_scenario() -> None:
        handle = await session.open_swarm_tab("about:blank")
        assert handle.target_id in session.swarm_target_ids
        assert handle.target_id in session.swarm_tabs
        # Also track a swarm target whose close goes directly through Target.closeTarget
        # so a transport failure raises out of close_swarm_tabs's close call.
        retry_target_id = "swarm-target-retry-direct"
        session.swarm_target_ids.add(retry_target_id)

        # 1. Failed close -> failed target retained for retry, invoked-only credit == 0.0
        fail_ops = tmp_path / "ops_close_fail"
        fail_ops.mkdir(parents=True, exist_ok=True)
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("FRACTALPUS_OPS_DIR", str(fail_ops))
            closed_fail = await session.close_swarm_tabs()
        assert retry_target_id not in closed_fail
        assert retry_target_id in session.swarm_target_ids
        _assert_invoked_only(
            _events_for(fail_ops, organ, "close_swarm_tabs"),
            organ_id=organ,
            action="close_swarm_tabs",
        )

        # 2. Retry succeeds -> target removed, paired invoked+effective
        transport.fail_close = False
        ok_ops = tmp_path / "ops_close_ok"
        ok_ops.mkdir(parents=True, exist_ok=True)
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("FRACTALPUS_OPS_DIR", str(ok_ops))
            closed_ok = await session.close_swarm_tabs()
        assert retry_target_id in closed_ok
        assert retry_target_id not in session.swarm_target_ids
        assert not session.swarm_tabs
        _assert_paired_effective(
            _events_for(ok_ops, organ, "close_swarm_tabs"),
            organ_id=organ,
            action="close_swarm_tabs",
        )

        # 3. No targets left -> invoked-only credit == 0.0
        noop_ops = tmp_path / "ops_close_noop"
        noop_ops.mkdir(parents=True, exist_ok=True)
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("FRACTALPUS_OPS_DIR", str(noop_ops))
            closed_noop = await session.close_swarm_tabs()
        assert not closed_noop
        _assert_invoked_only(
            _events_for(noop_ops, organ, "close_swarm_tabs"),
            organ_id=organ,
            action="close_swarm_tabs",
        )

    asyncio.run(_run_scenario())


def test_p1_trace_validator_nonempty_roundtrip_and_corrupted_transition(
    ops_dir: Path, tmp_path: Path
) -> None:
    organ = "fractalpus.ghost_hands.trace_validator"
    base_event: dict[str, Any] = {
        "v": trace_validator.SCHEMA_VERSION,
        "run": "wn1_02_run",
        "source": "sim",
        "agent": "agent_a",
        "task": "task_1",
        "seat": 0,
        "epoch": 1,
        "scene": 1,
        "target": "btn_submit",
        "branch": "main",
    }
    valid_events = [
        {**base_event, "seq": 0, "t_us": 1000, "kind": "observe", "ref": None, "approval": None, "reason": None},
        {**base_event, "seq": 1, "t_us": 2000, "kind": "approve", "ref": 0, "approval": None, "reason": None},
        {**base_event, "seq": 2, "t_us": 3000, "kind": "dispatch", "ref": 0, "approval": 1, "reason": None},
        {**base_event, "seq": 3, "t_us": 4000, "kind": "verify", "ref": 2, "approval": None, "reason": None},
    ]
    ndjson = trace_validator.serialize_trace_v1(valid_events)
    assert ndjson and ndjson.endswith("\n")
    _assert_paired_effective(
        _events_for(ops_dir, organ, "serialize_trace_v1"),
        organ_id=organ,
        action="serialize_trace_v1",
    )

    val_ok = trace_validator.validate_trace_v1(ndjson)
    assert val_ok.get("valid") is True
    assert val_ok.get("gate_passed") is True
    _assert_paired_effective(
        _events_for(ops_dir, organ, "validate_trace_v1"),
        organ_id=organ,
        action="validate_trace_v1",
    )

    # Corrupted transition: verify referencing observe instead of dispatch
    corrupted_events = [
        {**base_event, "seq": 0, "t_us": 1000, "kind": "observe", "ref": None, "approval": None, "reason": None},
        {**base_event, "seq": 1, "t_us": 2000, "kind": "verify", "ref": 0, "approval": None, "reason": None},
    ]
    bad_ndjson = trace_validator.serialize_trace_v1(corrupted_events)
    bad_ops = tmp_path / "ops_trace_corrupt"
    bad_ops.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FRACTALPUS_OPS_DIR", str(bad_ops))
        val_bad = trace_validator.validate_trace_v1(bad_ndjson)
    assert val_bad.get("valid") is False
    _assert_invoked_only(
        _events_for(bad_ops, organ, "validate_trace_v1"),
        organ_id=organ,
        action="validate_trace_v1",
    )


def test_p1_zero_axtree_gauntlet_execution_mode_and_credit(
    ops_dir: Path, tmp_path: Path
) -> None:
    organ = "fractalpus.ghost_hands.zero_axtree_gauntlet"
    art_dir = tmp_path / "gauntlet_exec_mode_artifacts"
    art_dir.mkdir(parents=True, exist_ok=True)
    gauntlet = zero_axtree_gauntlet.ZeroAxTreeGauntlet(
        mode=zero_axtree_gauntlet.PROVENANCE_SYNTHETIC_HEADLESS,
        defects_jsonl=tmp_path / "defects.jsonl",
        artifacts_dir=art_dir,
    )
    report = gauntlet.run(scenarios=("os_modal_bleed_chaos",))
    assert report.execution_mode == zero_axtree_gauntlet.EXECUTION_MODE_SIMULATED_IN_MEMORY
    assert report.live_verified is False

    events = _events_for(ops_dir, organ, "run_gauntlet")
    _assert_invoked_only(
        events,
        organ_id=organ,
        action="run_gauntlet",
    )
    for ev in events:
        detail = ev.get("detail") or {}
        assert "execution_mode" in detail
        assert "provenance" not in detail
    serialized = json.dumps(events)
    assert "conflicting_provenance" not in serialized
    assert "noncanonical_provenance" not in serialized
