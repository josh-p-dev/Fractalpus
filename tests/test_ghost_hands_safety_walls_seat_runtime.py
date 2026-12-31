"""Behavioral tests for Ghost Hands Canon Law 1 safety walls and seat runtime lease cleanup."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands import seat_runtime
from fractalpus.ghost_hands.safety_walls import (
    ActionTier,
    SafetyWallGate,
    TierPolicy,
)
from fractalpus.ghost_hands.seat_runtime import (
    CanonLawViolationError,
    NativeWindowsVirtualDesktopSeat,
    SeatRuntimeManager,
)


class _ExplodingCloseSeat(NativeWindowsVirtualDesktopSeat):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.closed = False

    def close(self) -> None:
        self.closed = True
        raise RuntimeError("boom on close")


class _TrackingSeat(NativeWindowsVirtualDesktopSeat):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.closed = False

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def gate(tmp_path: Path) -> SafetyWallGate:
    return SafetyWallGate(repo_root=tmp_path)


def test_tier_b_blocks_payments_auth_captcha_external_posts_and_destructive(
    gate: SafetyWallGate,
) -> None:
    cases = [
        ("checkout", "https://example.com/pay", {}),
        ("login", "https://example.com/signin", {}),
        ("click", "https://example.com/verify", {"captcha_detected": True}),
        ("post_public", "https://example.com/feed", {}),
        ("delete_prod", "https://api.example.com/clusters", {}),
        ("read", "https://example.com/id_rsa", {}),
    ]
    for action, target, ctx in cases:
        decision = gate.evaluate(action, target, context=ctx)
        assert not decision.allowed, f"Expected fail-closed for {action} {target}"
        assert decision.requires_human_handoff is True
        assert decision.tier in {ActionTier.TIER_B_HUMAN_CONFIRM.value, ActionTier.BLOCKED.value}


def test_malformed_action_descriptors_fail_closed(gate: SafetyWallGate) -> None:
    for bad_action in (None, "", "   ", 123, ["click"], {"kind": "click"}):
        decision = gate.evaluate(bad_action, "http://localhost:8000")  # type: ignore[arg-type]
        assert not decision.allowed
        assert decision.requires_human_handoff is True
        assert decision.rule_id == "MALFORMED_ACTION_DESCRIPTOR"

    bad_ctx = gate.evaluate("read", "http://localhost:8000", context="not-a-mapping")  # type: ignore[arg-type]
    assert not bad_ctx.allowed
    assert bad_ctx.requires_human_handoff is True
    assert bad_ctx.rule_id == "MALFORMED_ACTION_DESCRIPTOR"

    bad_target = gate.evaluate("read", ["http://localhost:8000"])  # type: ignore[arg-type]
    assert not bad_target.allowed
    assert bad_target.requires_human_handoff is True
    assert bad_target.rule_id == "MALFORMED_ACTION_DESCRIPTOR"


def test_benign_tier_a_read_and_local_actions_allowed(tmp_path: Path) -> None:
    policy = TierPolicy(repo_root=tmp_path)
    read_decision = policy.evaluate("read_text", "https://example.com/docs")
    assert read_decision.allowed is True
    assert read_decision.tier == ActionTier.TIER_A_AUTONOMOUS.value
    assert read_decision.requires_human_handoff is False

    local_click = policy.evaluate("click", "http://127.0.0.1:8080/app")
    assert local_click.allowed is True
    assert local_click.tier == ActionTier.TIER_A_AUTONOMOUS.value


def test_seat_runtime_lease_lifecycle_and_stale_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(
        seat_runtime._SURFACE_REGISTRY,
        "tracking_seat",
        _TrackingSeat,
    )
    monkeypatch.setitem(
        seat_runtime._SURFACE_REGISTRY,
        "exploding_seat",
        _ExplodingCloseSeat,
    )

    with SeatRuntimeManager() as mgr:
        s1 = mgr.acquire_lease("tracking_seat", owner_id="worker-a", ttl_seconds=5.0)
        s2 = mgr.acquire_lease("exploding_seat", owner_id="worker-b", ttl_seconds=5.0)
        assert mgr.get_seat(s1.seat_id) is s1
        assert mgr.get_lease(s1.seat_id) is not None

        # Refresh s1 so only s2 is stale
        lease1 = mgr.get_lease(s1.seat_id)
        lease2 = mgr.get_lease(s2.seat_id)
        assert lease1 is not None and lease2 is not None
        now = lease2.last_heartbeat_ns + 10 * 1_000_000_000
        assert mgr.heartbeat_lease(s1.seat_id, now_ns=now) is True

        released = mgr.cleanup_stale_leases(now_ns=now)
        assert released == [s2.seat_id]
        assert s2.closed is True
        assert mgr.get_seat(s2.seat_id) is None
        assert mgr.get_lease(s2.seat_id) is None
        assert mgr.get_seat(s1.seat_id) is s1

    # Context manager __exit__ releases remaining seats cleanly
    assert s1.closed is True
    assert mgr.list_seats() == []


def test_seat_runtime_lease_context_manager_cleans_up_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        seat_runtime._SURFACE_REGISTRY,
        "tracking_seat",
        _TrackingSeat,
    )
    mgr = SeatRuntimeManager()
    captured_seat: _TrackingSeat | None = None
    with pytest.raises(ValueError, match="boom"), mgr.lease(
        "tracking_seat",
        owner_id="err-worker",
        ttl_seconds=30.0,
    ) as seat:
        captured_seat = seat  # type: ignore[assignment]
        raise ValueError("boom")

    assert captured_seat is not None
    assert captured_seat.closed is True
    assert mgr.list_seats() == []


def test_seat_runtime_protects_desktop_1_and_has_no_invented_caps() -> None:
    with pytest.raises(CanonLawViolationError):
        NativeWindowsVirtualDesktopSeat(desktop_index=1)

    source = inspect.getsource(seat_runtime)
    for banned in ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS"):
        assert banned not in source
