"""Behavioral E2E tests for multi-app per-seat Tier B safety-wall & Canon Law 1 isolation.

Covers VK-2 (#6994):
1. Per-seat Tier B pause isolation across concurrent apps (payments, posts,
   destructive, login/CAPTCHA walls pause ONLY the affected seat while sibling
   creative seats continue running autonomously under Tier A).
2. Per-seat resume, abort, clear, and counter isolation under concurrent threads.
3. Strict Canon Law 1 hardware-input purity enforcement with zero app-specific
   hollowing shortcuts in both ``ClosedLoopAgent`` and ``safety_walls``.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fractalpus.ghost_hands.closed_loop_agent import (
    CANON_LAW_FORBIDDEN_BYPASSES,
    CLOSED_LOOP_HARD_WALLS,
    CanonLawViolationError,
    ClosedLoopAgent,
    InputActionSpec,
    ObservationFrame,
    check_canon_law_1,
    detect_hard_wall,
    encode_png_rgb,
)
from fractalpus.ghost_hands.safety_walls import (
    ActionTier,
    TierPolicy,
)


def _solid_png(width: int = 8, height: int = 8, rgb: tuple[int, int, int] = (10, 20, 30)) -> bytes:
    return encode_png_rgb(width, height, bytes(rgb) * (width * height))


class TestPerSeatTierBPauseIsolation:
    """Verify Tier B / hard-wall pauses isolate strictly to the affected seat."""

    @pytest.mark.parametrize(
        ("paused_seat", "action", "target", "surface", "context"),
        [
            (
                "seat-payments",
                "click",
                "https://shop.example.com/checkout",
                "browser",
                {"text": "Complete payment checkout with credit card"},
            ),
            (
                "seat-social",
                "post_public",
                "https://social.example.com/compose",
                "browser",
                {"external_public_comms": True},
            ),
            (
                "seat-ops",
                "delete_prod",
                "https://cloud.example.com/clusters/prod",
                "browser",
                {},
            ),
            (
                "seat-auth",
                "click",
                "https://app.example.com/login",
                "browser",
                {"login_required": True},
            ),
            (
                "seat-captcha",
                "click",
                "https://portal.example.com/verify",
                "browser",
                {"captcha_detected": True},
            ),
        ],
    )
    def test_wall_pauses_only_affected_seat_not_creative_siblings(
        self,
        tmp_path: Path,
        paused_seat: str,
        action: str,
        target: str,
        surface: str,
        context: dict[str, object],
    ) -> None:
        policy = TierPolicy(repo_root=tmp_path)

        # Trigger wall on one seat.
        decision = policy.evaluate(
            action,
            target,
            surface=surface,
            context=context,
            seat_id=paused_seat,
        )
        assert not decision.allowed
        state = policy.get_seat_state(paused_seat)
        assert state is not None
        assert state.status == "paused"

        # Sibling creative seats on local/desktop surfaces remain autonomous.
        for sibling in ("seat-blender", "seat-reaper", "seat-local-ui"):
            sib_decision = policy.evaluate(
                "click",
                "http://127.0.0.1:8080/canvas",
                surface="browser" if sibling == "seat-local-ui" else "desktop",
                seat_id=sibling,
            )
            assert sib_decision.allowed
            assert sib_decision.tier == ActionTier.TIER_A_AUTONOMOUS.value
            assert policy.get_seat_state(sibling) is None
            counts = policy.get_seat_counts(sibling)
            assert counts["tier_a_allowed"] == 1
            assert counts["tier_b_paused"] == 0
            assert counts["blocked"] == 0

    def test_resume_abort_clear_are_per_seat(self, tmp_path: Path) -> None:
        policy = TierPolicy(repo_root=tmp_path)

        policy.pause_seat("seat-a", reason="payment_wall", hard_wall_id="outbound_financial_spend")
        policy.pause_seat("seat-b", reason="auth_wall", hard_wall_id="missing_login_or_mfa")

        resumed = policy.resume_seat("seat-a")
        assert resumed.status == "resumed"
        assert policy.get_seat_state("seat-a").status == "resumed"  # type: ignore[union-attr]
        # seat-b must stay paused.
        assert policy.get_seat_state("seat-b").status == "paused"  # type: ignore[union-attr]

        aborted = policy.abort_seat("seat-b", reason="user_cancelled")
        assert aborted.status == "aborted"
        assert policy.get_seat_state("seat-a").status == "resumed"  # type: ignore[union-attr]

        # Aborted seat refuses further actions while resumed seat proceeds.
        blocked_decision = policy.evaluate("click", "http://127.0.0.1:9000", seat_id="seat-b")
        assert not blocked_decision.allowed
        allowed_decision = policy.evaluate("click", "http://127.0.0.1:9000", seat_id="seat-a")
        assert allowed_decision.allowed

        policy.clear_seat_state("seat-b")
        assert policy.get_seat_state("seat-b") is None
        assert policy.get_seat_state("seat-a") is not None

    def test_concurrent_multi_seat_isolation_thread_safe(self, tmp_path: Path) -> None:
        policy = TierPolicy(repo_root=tmp_path)
        creative_seats = [f"seat-creative-{i}" for i in range(6)]
        paused_seats = [f"seat-wall-{i}" for i in range(4)]

        def run_creative(sid: str) -> bool:
            dec = policy.evaluate("click", "http://localhost:3000/tool", surface="desktop", seat_id=sid)
            return dec.allowed and dec.tier == ActionTier.TIER_A_AUTONOMOUS.value

        def run_wall(sid: str) -> bool:
            dec = policy.evaluate(
                "click",
                "https://pay.example.com/checkout",
                surface="browser",
                context={"payment_required": True},
                seat_id=sid,
            )
            return not dec.allowed

        with ThreadPoolExecutor(max_workers=10) as pool:
            creative_results = list(pool.map(run_creative, creative_seats))
            wall_results = list(pool.map(run_wall, paused_seats))

        assert all(creative_results)
        assert all(wall_results)
        for sid in creative_seats:
            assert policy.get_seat_state(sid) is None
        for sid in paused_seats:
            st = policy.get_seat_state(sid)
            assert st is not None and st.status == "paused"


class TestCanonLaw1AndHardWallEnforcement:
    """Verify strict Canon Law 1 hardware-input enforcement & zero hollowing shortcuts."""

    @pytest.mark.parametrize("bypass", CANON_LAW_FORBIDDEN_BYPASSES)
    def test_check_canon_law_1_rejects_every_forbidden_bypass(self, bypass: str) -> None:
        action = InputActionSpec(intent="render scene", metadata={"driver": bypass})
        assert check_canon_law_1(action) == bypass

    def test_check_canon_law_1_allows_hardware_input(self) -> None:
        action = InputActionSpec(
            intent="click export button",
            action_type="click",
            metadata={"driver": "win32_sendinput", "channel": "hardware_hid"},
        )
        assert check_canon_law_1(action) is None

    def test_closed_loop_strict_raises_on_bypass_before_actuation(self) -> None:
        actuated: list[dict[str, object]] = []
        agent = ClosedLoopAgent(
            strict_canon_law=True,
            actuator=lambda _a, t: actuated.append(dict(t)) or {"ok": True},
        )
        obs = ObservationFrame(window_title="Blender", frame_png=_solid_png())
        bypass_action = InputActionSpec(
            intent="export mesh",
            metadata={"backend": "bpy_bypass"},
        )
        with pytest.raises(CanonLawViolationError) as exc_info:
            agent.step(bypass_action, observation=obs)
        assert exc_info.value.bypass == "bpy_bypass"
        assert actuated == []

    def test_closed_loop_non_strict_blocks_without_dispatch(self) -> None:
        actuated: list[dict[str, object]] = []
        agent = ClosedLoopAgent(
            strict_canon_law=False,
            actuator=lambda _a, t: actuated.append(dict(t)) or {"ok": True},
        )
        obs = ObservationFrame(window_title="REAPER", frame_png=_solid_png())
        bypass_action = InputActionSpec(
            intent="render audio",
            metadata={"method": "renderproject"},
        )
        res = agent.step(bypass_action, observation=obs)
        assert not res.success
        assert not res.dispatched
        assert res.grounding_source == "blocked_canon_law_1"
        assert "renderproject" in res.reason
        assert actuated == []

    @pytest.mark.parametrize("wall", CLOSED_LOOP_HARD_WALLS)
    def test_closed_loop_hard_wall_pauses_before_grounding_or_actuation(self, wall: str) -> None:
        actuated: list[dict[str, object]] = []
        agent = ClosedLoopAgent(
            strict_canon_law=True,
            actuator=lambda _a, t: actuated.append(dict(t)) or {"ok": True},
        )
        obs = ObservationFrame(window_title="Browser", frame_png=_solid_png())
        action = InputActionSpec(intent="continue", wall_signals=(wall,))
        assert detect_hard_wall(action, obs) == wall

        res = agent.step(action, observation=obs)
        assert not res.success
        assert res.paused
        assert res.wall_triggered == wall
        assert not res.dispatched
        assert res.grounding_source == "blocked_hard_wall"
        assert actuated == []
