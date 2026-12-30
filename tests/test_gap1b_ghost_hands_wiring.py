"""Behavioral wiring tests for Gap #1B Ghost Hands runtime & organ probe."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands import get_ghost_hands_runtime
from fractalpus.ghost_hands.bloodshot_ux_crucible import encode_png_rgb
from fractalpus.ghost_hands.closed_loop_agent import InputActionSpec, ObservationFrame
from fractalpus.ghost_hands.menu_hotkey_discovery import MenuItemNode
from fractalpus.ghost_hands.runtime import WIRED_ORGAN_IDS, GhostHandsRuntime
from fractalpus.ghost_hands.spatial_ui_memory import ActionAnchorBinding
from fractalpus.organ_probes._common import OrganProbeContext
from fractalpus.organ_probes.ghost_hands_cul import audit_ghost_hands_cul

WORKTREE_ROOT = Path(__file__).resolve().parent.parent


def _solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    return encode_png_rgb(width, height, bytes(rgb) * (width * height))


def test_runtime_entrypoint_exposes_all_eleven_wired_organs(tmp_path: Path) -> None:
    runtime = get_ghost_hands_runtime(repo_root=tmp_path)
    assert isinstance(runtime, GhostHandsRuntime)

    snap = runtime.status()
    assert snap["organ_id"] == "fractalpus.ghost_hands.runtime"
    assert set(WIRED_ORGAN_IDS).issubset(set(snap["wired_organs"]))
    assert len(WIRED_ORGAN_IDS) == 11
    assert snap["detected_os"] in {"windows", "linux", "macos"}


def test_platform_matrix_ssrf_and_hard_walls(tmp_path: Path) -> None:
    runtime = get_ghost_hands_runtime(repo_root=tmp_path)
    assert isinstance(runtime, GhostHandsRuntime)

    report = runtime.probe_platform(os_override="linux", probe_overrides={"linux_xvfb_wayland_atspi": True})
    assert report.detected_os == "linux"
    assert "linux_xvfb_wayland_atspi" in report.active_backends

    blocked = runtime.check_target_url("http://169.254.169.254/latest/meta-data/")
    assert blocked.allowed is False
    assert blocked.violation_code == "cloud_metadata_blocked"

    allowed = runtime.check_target_url(
        "https://example.com/app",
        resolver=lambda _host: ["93.184.216.34"],
    )
    assert allowed.allowed is True

    wall = runtime.check_hard_walls("Proceed to checkout payment", "https://shop.example.com/pay")
    assert wall.triggered is True
    assert wall.wall_type == "payment"


def test_spatial_memory_gateway_and_ux_crucible_wire_together(tmp_path: Path) -> None:
    runtime = get_ghost_hands_runtime(repo_root=tmp_path)
    assert isinstance(runtime, GhostHandsRuntime)

    anchors = runtime.record_spatial_observation(
        "obs_1",
        "win_main",
        "frame_abc",
        1,
        [
            {
                "semantic_object_id": "btn_export",
                "element_fingerprint": "fp_export",
                "roi_norm_milli": (100, 100, 300, 200),
            }
        ],
    )
    assert len(anchors) == 1

    binding = ActionAnchorBinding(
        semantic_object_id="btn_export",
        window_id="win_main",
        layout_version=1,
        frame_hash="frame_abc",
        modality="still",
    )
    decision = runtime.authorize_spatial_action("click", binding, ui_text="Export JSON")
    assert decision.allowed is True
    assert decision.status == "verified"

    stale_binding = ActionAnchorBinding(
        semantic_object_id="btn_export",
        window_id="win_main",
        layout_version=99,
        frame_hash="frame_abc",
        modality="still",
    )
    stale = runtime.authorize_spatial_action("click", stale_binding, ui_text="Export JSON")
    assert stale.allowed is False
    assert stale.status == "needs_reobserve"

    crucible_report = runtime.run_ux_crucible(suite="core", seed=7, ops_dir=tmp_path / ".ops")
    assert crucible_report.total_cases > 0
    assert crucible_report.adapter_invocations["spatial"] > 0
    assert crucible_report.adapter_invocations["gateway"] > 0
    assert crucible_report.reference_fallbacks["spatial"] == 0
    assert crucible_report.reference_fallbacks["gateway"] == 0
    assert crucible_report.wired_live_organs is False
    assert all(inv.passed for inv in crucible_report.invariants)


def test_closed_loop_menu_hotkey_delta_and_receipt_emission(tmp_path: Path) -> None:
    runtime = get_ghost_hands_runtime(repo_root=tmp_path)
    assert isinstance(runtime, GhostHandsRuntime)

    menu_items = [
        MenuItemNode(name="Export Artifact", path=("File", "Export Artifact"), hotkey="Ctrl+E"),
    ]
    match = runtime.resolve_menu_intent("export artifact", menu_items)
    assert match is not None
    assert match.item.name == "Export Artifact"
    assert match.action_kind == "hotkey"

    before_png = _solid_png(16, 16, (10, 10, 10))
    after_png = _solid_png(16, 16, (220, 220, 220))
    delta = runtime.verify_action_delta(before_png=before_png, after_png=after_png)
    assert delta.verified is True
    assert delta.method == "pixel_diff"

    snapshot = runtime.extract_menu_snapshot(
        menu_provider=lambda: [{"name": "Save", "path": ["File", "Save"], "hotkey": "Ctrl+S"}]
    )
    assert snapshot.items[0].name == "Save"

    dispatched_targets: list[dict[str, Any]] = []
    agent = runtime.create_closed_loop_agent(
        actuator=lambda _act, target: dispatched_targets.append(target) or {"ok": True}
    )
    res = runtime.run_closed_loop_step(
        InputActionSpec(intent="Save", action_type="hotkey"),
        observation=ObservationFrame(frame_png=before_png, menu_snapshot=snapshot),
        post_observation=ObservationFrame(frame_png=after_png, menu_snapshot=snapshot),
        agent=agent,
    )
    assert res.success is True
    assert res.dispatched is True
    assert len(dispatched_targets) == 1
    assert runtime.outcomes_log_path.is_file()


def test_playbook_compile_replay_notifier_watch_and_focus_snapshot(tmp_path: Path) -> None:
    runtime = get_ghost_hands_runtime(repo_root=tmp_path)
    assert isinstance(runtime, GhostHandsRuntime)

    trace = {
        "success": True,
        "ui_state": {"page": "dashboard", "version": 1},
        "steps": [
            {
                "action": "navigate",
                "selector": "body",
                "roi_anchor": [0.0, 0.0, 1.0, 1.0],
                "url": "https://example.com/items/{{item_id}}",
                "expected_post_state": {"loaded": True},
            }
        ],
    }
    pb = runtime.compile_playbook(
        [
            {**trace, "params": {"item_id": "1"}},
            {**trace, "params": {"item_id": "2"}},
            {**trace, "params": {"item_id": "3"}},
        ],
        playbook_id="pb_items",
        resolver=lambda _h: ["93.184.216.34"],
    )
    outcome = runtime.replay_playbook(
        pb,
        params={"item_id": "42"},
        current_ui_state=trace["ui_state"],
        resolver=lambda _h: ["93.184.216.34"],
        step_executor=lambda _step: {"loaded": True},
    )
    assert outcome.status == "replayed_zero_cost"
    assert outcome.replay_cost_usd == 0.0

    err_buf = io.StringIO()
    receipt = runtime.notify_pause(
        "tab-1",
        "ho-1",
        "missing_login_or_mfa",
        which_fn=lambda _name: None,
        stderr_stream=err_buf,
    )
    assert receipt.fallback_used is True
    assert "Ghost Hands Paused" in err_buf.getvalue()

    server = runtime.create_watch_server(host="127.0.0.1", port=0)
    assert server.notifier == runtime.notify_pause
    with pytest.raises(ValueError):
        runtime.create_watch_server(host="0.0.0.0", port=0)

    focus_snap = runtime.snapshot_focus_and_cursor()
    assert "foreground_hwnd" in focus_snap
    assert "cursor_pos" in focus_snap


def test_bloodshot_runtime_parity_audit_and_dispatch(tmp_path: Path) -> None:
    runtime = get_ghost_hands_runtime(repo_root=tmp_path)
    assert isinstance(runtime, GhostHandsRuntime)

    parity = runtime.query_bloodshot_parity("parity")
    assert parity["ok"] is True
    assert parity["count"] > 0

    film_file = tmp_path / "bad.blood"
    film_file.write_text("let x = alpha_map\n", encoding="utf-8")
    audit = runtime.audit_bloodshot(film_file, target_mode="portable")
    assert audit["ok"] is False
    assert any(f["rule_id"] == "BS001" for f in audit["findings"])

    assert runtime.dispatch_bloodshot(["health"]) == 0


def _make_probe_ctx(repo_root: Path) -> OrganProbeContext:
    cfg = {"ghost_hands": {"enabled": True}}
    return OrganProbeContext(
        spec={"id": "ghost_hands_cul", "name": "Ghost Hands", "required": True, "optional_until_merged": False},
        repo_root=repo_root,
        package_root=WORKTREE_ROOT,
        shipped_cfg=cfg,
        active_cfg=cfg,
        init_res={"ok": True, "generated_config": cfg},
        has_prior_waves=True,
    )


def test_ghost_hands_probe_promotes_out_of_dormant_on_live_evidence(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    # Prior wave exists, zero Ghost Hands evidence -> DORMANT.
    (ops / "routing_ledger.jsonl").write_text('{"wave": 1}\n', encoding="utf-8")
    res_dormant = audit_ghost_hands_cul(_make_probe_ctx(tmp_path))
    assert res_dormant["verdict"] == "DORMANT"

    # Real runtime invocation emits ghost_hands_outcomes.jsonl -> ACTIVE_LIVE.
    runtime = get_ghost_hands_runtime(repo_root=tmp_path)
    assert isinstance(runtime, GhostHandsRuntime)
    runtime.run_closed_loop_step(
        InputActionSpec(intent="noop"),
        observation=ObservationFrame(),
    )
    res_outcomes = audit_ghost_hands_cul(_make_probe_ctx(tmp_path))
    assert res_outcomes["verdict"] == "ACTIVE_LIVE"

    # Also promotes via capability_ledger.jsonl live ghost_hands events.
    ledger_dir = tmp_path / "ledger_case"
    (ledger_dir / ".ops").mkdir(parents=True)
    (ledger_dir / ".ops" / "routing_ledger.jsonl").write_text('{"wave": 1}\n', encoding="utf-8")
    (ledger_dir / ".ops" / "capability_ledger.jsonl").write_text(
        json.dumps(
            {
                "organ_id": "fractalpus.ghost_hands.runtime",
                "state": "invoked",
                "provenance": "live_execution",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    res_ledger = audit_ghost_hands_cul(_make_probe_ctx(ledger_dir))
    assert res_ledger["verdict"] == "ACTIVE_LIVE"

    # Synthetic-only ledger events must NOT promote out of DORMANT.
    synth_dir = tmp_path / "synth_case"
    (synth_dir / ".ops").mkdir(parents=True)
    (synth_dir / ".ops" / "routing_ledger.jsonl").write_text('{"wave": 1}\n', encoding="utf-8")
    (synth_dir / ".ops" / "capability_ledger.jsonl").write_text(
        json.dumps(
            {
                "organ_id": "fractalpus.ghost_hands.runtime",
                "state": "invoked",
                "provenance": "synthetic_test",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    res_synth = audit_ghost_hands_cul(_make_probe_ctx(synth_dir))
    assert res_synth["verdict"] == "DORMANT"
