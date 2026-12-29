"""Behavioral integration tests for Awakening A2 Ghost Hands Spine Wiring.

Verifies:
- #2197: ChoreographyBarrier, ForegroundFocusGuard, DeterministicTeardownRegistry on default GhostHands & MultiAppChoreographer paths
- #2199: Transactional Visual Pre/Post-Condition verification & rollback hook
- #2181: Grounding cascade Tier 0 -> Tier 1 local visual fallback
- #2193: browser_farm_v2 dynamic governance, per-tab Tier-B handoff, and [UNTRUSTED_WEB_CONTENT] fencing
- #2188: cerebellum_daemon LiveTrajectoryRecorder automatic recording & secret redaction
- Bucket A safety preservation: kill-switch fail-closed, Tier-B confirmation, Hard Privacy Rail
- ts_05: dogfood_native_gui dynamic HDESK lane scaling (>6 when RAM permits, scales back under low-RAM)
- ts_13: 4 deleted v3.4.1 scripts no longer exist
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.browser_farm_v2 import (
    DynamicFarmGovernor,
    TabFetchOutcome,
    TabJob,
    TAB_STATUS_COMPLETED,
    TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF,
)
from fractalpus.ghost_hands.choreographer import (
    ChoreographyLaneSpec,
    ChoreographyPlan,
    MultiAppChoreographer,
    validate_capture_spec,
)
from fractalpus.ghost_hands.dogfood_native_gui import compute_dynamic_hdesk_lane_count
from fractalpus.ghost_hands.errors import PermissionDeniedError
from fractalpus.ghost_hands.ghost_hands import GhostHands, GhostHandsConfig
from fractalpus.ghost_hands.grounding_cascade import (
    GroundingTarget,
    TIER_1_VISUAL_LOCAL,
    TieredGroundingCascade,
)
from fractalpus.ghost_hands.hdesk_barrier import (
    DeterministicTeardownRegistry,
    ForegroundFocusGuard,
    ForegroundSnapshot,
)
from fractalpus.ghost_hands.jev_vision_pyramid import compute_dhash_64, encode_png_rgb
from fractalpus.ghost_hands.pool_scheduler import SURFACE_DESKTOP_HDESK
from fractalpus.ghost_hands.swarm_choreographer import VisualAssertionSpec
from fractalpus.ghost_hands.tier_policy import TierPolicy

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeFocusProbe:
    """Deterministic foreground focus probe for unit/integration tests."""

    def __init__(self, initial_hwnd: int = 1001, desktop_name: str = "Default") -> None:
        self.hwnd = initial_hwnd
        self.desktop_name = desktop_name
        self.restored_hwnds: list[int] = []

    def snapshot(self) -> ForegroundSnapshot:
        return ForegroundSnapshot(
            hwnd=self.hwnd,
            desktop_name=self.desktop_name,
            window_title=f"win-{self.hwnd}",
            pid=1234,
            platform="win32",
        )

    def restore_foreground(self, hwnd: int) -> bool:
        self.restored_hwnds.append(hwnd)
        self.hwnd = hwnd
        return True


def _make_png_with_box(width: int, height: int, box_rgb: tuple[int, int, int]) -> bytes:
    """Create a minimal synthetic RGB PNG with a high-contrast centered box."""
    pixels = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            idx = (y * width + x) * 3
            if width // 4 <= x < (3 * width) // 4 and height // 4 <= y < (3 * height) // 4:
                pixels[idx : idx + 3] = bytes(box_rgb)
            else:
                pixels[idx : idx + 3] = b"\x10\x10\x10"
    return encode_png_rgb(width, height, bytes(pixels))


class _FakeBrowserFarmBackend:
    """In-memory BrowserFarmBackend for deterministic browser_farm_v2 tests."""

    def __init__(self, responses: dict[str, TabFetchOutcome]) -> None:
        self._responses = dict(responses)
        self.closed_tabs: list[str] = []

    @property
    def protected_user_target_ids(self) -> frozenset[str]:
        return frozenset({"user-tab-protected-1"})

    async def execute_tab(self, job: TabJob) -> TabFetchOutcome:
        return self._responses[job.job_id]

    async def reconnect(self) -> None:
        return None

    async def close_swarm_tab(self, target_id: str) -> None:
        self.closed_tabs.append(target_id)


def test_ghost_hands_default_spine_exercises_barrier_focus_guard_and_teardown(
    tmp_path: Path,
) -> None:
    """#2197: Default GhostHands facade exercises ChoreographyBarrier, ForegroundFocusGuard, and DeterministicTeardownRegistry."""
    probe = _FakeFocusProbe(initial_hwnd=4242)
    teardown_order: list[str] = []
    registry = DeterministicTeardownRegistry()
    registry.register("res-1", "test", lambda: teardown_order.append("res-1"))
    registry.register("res-2", "test", lambda: teardown_order.append("res-2"))

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path),
        focus_guard=ForegroundFocusGuard(probe=probe, fail_closed=True, auto_restore=True),
        teardown_registry=registry,
    )

    res = gh.computer_do(
        "notepad.exe",
        ["inspect"],
        backend=lambda _spec: {"ok": True, "action": "inspect"},
    )
    assert res["ok"] is True
    assert res["barrier_receipt"] is not None
    assert res["barrier_receipt"]["lane_id"] == "computer_do:notepad.exe"
    assert res["focus_receipt"] is not None
    assert res["focus_receipt"]["intact"] is True
    assert res["teardown_report"] is not None
    assert teardown_order == ["res-2", "res-1"]


def test_ghost_hands_focus_theft_fails_closed_and_restores(tmp_path: Path) -> None:
    """#2197: Foreground focus theft NEVER fails open; it fails closed and auto-restores."""
    probe = _FakeFocusProbe(initial_hwnd=5000)
    rolled_back: list[str] = []
    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path),
        focus_guard=ForegroundFocusGuard(probe=probe, fail_closed=True, auto_restore=True),
    )

    def _steal_focus(_spec: dict[str, Any]) -> dict[str, Any]:
        probe.hwnd = 9999
        return {"ok": True}

    res = gh.computer_do(
        "calc.exe",
        ["inspect"],
        context={"rollback": lambda ctx, _exc: rolled_back.append(ctx["lane_id"])},
        backend=_steal_focus,
    )
    assert res["ok"] is False
    assert res["reason"] == "FOCUS_VIOLATION"
    assert res["focus_receipt"]["intact"] is False
    assert probe.restored_hwnds == [5000]
    assert rolled_back == ["computer_do:calc.exe"]


def test_transactional_visual_postcondition_failure_triggers_rollback(
    tmp_path: Path,
) -> None:
    """#2199: Failed VisualAssertionSpec triggers rollback hook and emits RollbackReceipt."""
    probe = _FakeFocusProbe(initial_hwnd=7000)
    expected_png = _make_png_with_box(32, 32, (240, 240, 240))
    wrong_png = _make_png_with_box(32, 32, (16, 16, 16))
    expected_dhash = compute_dhash_64(expected_png)
    wrong_dhash = compute_dhash_64(wrong_png)
    assert expected_dhash != wrong_dhash

    rollback_calls: list[dict[str, Any]] = []
    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path),
        focus_guard=ForegroundFocusGuard(probe=probe, fail_closed=True),
    )

    post_spec = VisualAssertionSpec(
        expected_dhash=expected_dhash,
        max_dhash_distance=0,
        capture_frame=lambda _ctx: wrong_png,
        label="post_submit_check",
    )
    res = gh.computer_do(
        "app.exe",
        ["inspect"],
        context={
            "post_visual_assertion": post_spec,
            "rollback": lambda ctx, exc: rollback_calls.append({"ctx": ctx, "err": str(exc)}),
        },
        backend=lambda _spec: {"ok": True},
    )
    assert res["ok"] is False
    assert res["reason"] == "VISUAL_ASSERTION_FAILED"
    assert len(res["visual_assertion_receipts"]) == 1
    assert res["visual_assertion_receipts"][0]["passed"] is False
    assert len(res["rollback_receipts"]) == 1
    assert res["rollback_receipts"][0]["status"] == "ROLLED_BACK"
    assert len(rollback_calls) == 1

    # Also verify MultiAppChoreographer default focus guard + visual assertion + rollback
    choreo_rollbacks: list[str] = []
    choreo = MultiAppChoreographer(
        repo_root=tmp_path,
        artifact_dir=tmp_path / ".ops" / "artifacts",
        focus_guard=ForegroundFocusGuard(probe=probe, fail_closed=True),
    )
    try:
        plan = ChoreographyPlan(
            plan_id="visual-rollback-plan",
            lanes=(
                ChoreographyLaneSpec(
                    lane_id="lane-vis",
                    surface_kind=SURFACE_DESKTOP_HDESK,
                    app_origin="app://demo",
                    action="inspect",
                    post_visual_assertion=post_spec,
                    rollback=lambda ctx, _exc: choreo_rollbacks.append(ctx["lane_id"]),
                ),
            ),
        )
        rep = choreo.run(plan)
        assert rep.status == "FAILED"
        assert len(rep.visual_assertion_receipts) == 1
        assert rep.visual_assertion_receipts[0]["passed"] is False
        assert len(rep.rollback_receipts) == 1
        assert rep.rollback_receipts[0]["status"] == "ROLLED_BACK"
        assert choreo_rollbacks == ["lane-vis"]
    finally:
        choreo.close()


def test_grounding_cascade_visual_local_fallback_on_empty_axtree() -> None:
    """#2181: TieredGroundingCascade falls back to local visual grounding when AXTree is empty."""
    png = _make_png_with_box(64, 64, (250, 250, 250))
    cascade = TieredGroundingCascade()
    target = GroundingTarget(
        target_id="submit-btn",
        role="button",
        name="Submit",
        expected_bbox=(16, 16, 48, 48),
        relative_anchor=(0.5, 0.5),
    )
    receipt = cascade.ground(target, ax_nodes=[], image_bytes=png)
    assert receipt.tier_used == TIER_1_VISUAL_LOCAL
    assert receipt.hit is True
    assert receipt.bbox is not None


def test_ghost_hands_browser_farm_v2_integration_and_fencing(tmp_path: Path) -> None:
    """#2193: GhostHands wires DynamicFarmGovernor + HyperParallelBrowserFarmV2 with Tier-B isolation & fencing."""
    governor = DynamicFarmGovernor(
        min_free_ram_gb=2.0,
        per_tab_ram_mb=128.0,
        headroom_probe=lambda: {
            "ram_available_bytes": 16 * (1024**3),
            "cpu_count": 16,
        },
    )
    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path),
        browser_farm_governor=governor,
    )

    # 1. Default browse_swarm exposes farm_v2_telemetry with dynamic concurrency
    bs = gh.browse_swarm(
        ["https://example.test/a", "https://example.test/b"],
        transport=lambda tab: {"ok": True, "content": f"hello {tab['url']}"},
    )
    assert bs["ok"] is True
    assert bs["farm_v2_telemetry"]["admissible_concurrency"] > 32
    assert all("[UNTRUSTED_WEB_CONTENT" in t["content"] for t in bs["tabs"])

    # 2. run_browser_farm_v2 isolates Tier-B CAPTCHA tab while sibling completes
    backend = _FakeBrowserFarmBackend(
        {
            "job-ok": TabFetchOutcome(
                target_id="swarm-tab-ok",
                http_status=200,
                title="Docs",
                body="<html><title>Docs</title><body>Safe technical docs</body></html>",
            ),
            "job-captcha": TabFetchOutcome(
                target_id="swarm-tab-cap",
                http_status=200,
                title="Verify",
                body="<html><body>Please complete reCAPTCHA to verify you are human</body></html>",
            ),
        }
    )
    report = gh.run_browser_farm_v2(
        [
            TabJob(job_id="job-ok", url="https://example.test/docs"),
            TabJob(job_id="job-captcha", url="https://example.test/gate"),
        ],
        backend=backend,
    )
    assert report.completed_count == 1
    assert report.paused_handoff_count == 1
    by_id = {r.job_id: r for r in report.results}
    assert by_id["job-ok"].status == TAB_STATUS_COMPLETED
    assert "[UNTRUSTED_WEB_CONTENT" in by_id["job-ok"].content_excerpt
    assert by_id["job-captcha"].status == TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF


def test_ghost_hands_cerebellum_trajectory_recording_and_redaction(tmp_path: Path) -> None:
    """#2188: GhostHands automatically records successful trajectories to .ops/cerebellum/ with secret redaction."""
    probe = _FakeFocusProbe(initial_hwnd=8181)
    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path),
        focus_guard=ForegroundFocusGuard(probe=probe, fail_closed=True),
    )
    res = gh.computer_do(
        "editor.exe",
        ["inspect"],
        context={"api_key": "sk-supersecret123456"},
        backend=lambda _spec: {"ok": True, "note": "done"},
    )
    assert res["ok"] is True
    assert res["trajectory_id"] is not None
    log_path = tmp_path / ".ops" / "cerebellum" / "trajectories.jsonl"
    assert log_path.is_file()
    raw_text = log_path.read_text(encoding="utf-8")
    assert "sk-supersecret123456" not in raw_text
    assert "ghost_hands.computer_do" in raw_text


def test_bucket_a_safety_kill_switch_tier_b_and_privacy_rail(tmp_path: Path) -> None:
    """Bucket A Immutable: kill-switch fail-closed, Tier-B confirmation, and Hard Privacy Rail."""
    ks_path = tmp_path / ".ops" / "ghost_hands_kill_switch"
    ks_path.parent.mkdir(parents=True, exist_ok=True)
    ks_path.write_text("STOP", encoding="utf-8")

    gh = GhostHands(
        GhostHandsConfig(repo_root=tmp_path, kill_switch_path=str(ks_path)),
        policy=TierPolicy(repo_root=tmp_path, kill_switch_path=ks_path),
    )
    ks_res = gh.computer_do("notepad.exe", ["inspect"])
    assert ks_res["ok"] is False
    assert ks_res["reason"] == "KILL_SWITCH_ENGAGED"

    # Remove kill switch and verify Tier-B payment gate still pauses
    ks_path.unlink()
    tb_res = gh.browse_swarm(
        [{"url": "https://shop.test/checkout", "action": "submit_payment"}]
    )
    assert tb_res["paused_tier_b_count"] == 1
    assert tb_res["tabs"][0]["status"] == "paused_tier_b"

    # Hard Privacy Rail rejects tracked public directories
    with pytest.raises(PermissionDeniedError):
        validate_capture_spec(tmp_path / "docs" / "captures", repo_root=tmp_path)


def test_ts_05_dynamic_hdesk_scaling_above_6_and_low_ram_backpressure() -> None:
    """ts_05: dogfood_native_gui allows hdesk_count > 6 when RAM permits and scales back under low RAM."""
    high_ram = compute_dynamic_hdesk_lane_count(
        12,
        available_ram_mb=16384.0,
    )
    assert high_ram["effective_hdesk_count"] == 12
    assert high_ram["effective_hdesk_count"] > 6
    assert high_ram["governing_constraint"] == "requested"

    low_ram = compute_dynamic_hdesk_lane_count(
        12,
        available_ram_mb=1536.0,
    )
    assert low_ram["effective_hdesk_count"] < 12
    assert low_ram["effective_hdesk_count"] >= 1
    assert low_ram["governing_constraint"] == "os_available_ram"


def test_ts_13_deleted_v341_scripts_do_not_exist() -> None:
    """ts_13: Confirm the 4 deleted v3.4.1 scripts no longer exist."""
    deleted_scripts = (
        "scripts/cul_dogfood_triage.py",
        "scripts/cul_dogfood_browser.py",
        "scripts/cul_dogfood_native.py",
        "scripts/cul_live_counterfactual_regression.py",
    )
    for rel_path in deleted_scripts:
        assert not (REPO_ROOT / rel_path).exists(), f"Expected deleted script to be absent: {rel_path}"
