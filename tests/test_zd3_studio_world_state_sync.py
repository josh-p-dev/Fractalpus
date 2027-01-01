"""Behavioral tests for Canon Law 1 studio world-state sync and WorldStateFabric bridge."""

from __future__ import annotations

import math
from pathlib import Path
from types import MappingProxyType

import pytest
from fractalpus.ghost_hands.studio_world_state_sync import (
    HARDWARE_INPUT_CHANNELS,
    READONLY_PERCEPTION_SOURCES,
    HardwareInputLease,
    PerceptionObservation,
    StudioWorldStateSync,
    SyncReceipt,
)

from fractalpus.ghost_hands.world_state import SharedWorldState, WorldStateFabric


def _make_obs(
    *,
    surface_id: str = "surface_alpha",
    target_key: str = "panel_primary",
    epoch: int = 1,
    captured_at_ms: int = 1_000,
    ttl_ms: int = 5_000,
    bbox: tuple[int, int, int, int] = (10, 20, 110, 80),
    source: str = "visual",
    confidence: float = 0.92,
    digest: str = "sha256:abc123",
    metadata: dict[str, object] | None = None,
) -> PerceptionObservation:
    return PerceptionObservation(
        surface_id=surface_id,
        target_key=target_key,
        epoch=epoch,
        captured_at_ms=captured_at_ms,
        ttl_ms=ttl_ms,
        bbox=bbox,
        source=source,
        confidence=confidence,
        digest=digest,
        metadata={} if metadata is None else metadata,
    )


class TestPerceptionObservation:
    def test_creation_and_immutability(self) -> None:
        source_meta: dict[str, object] = {"layer": "main", "count": 2}
        obs = _make_obs(metadata=source_meta)

        assert obs.surface_id == "surface_alpha"
        assert obs.target_key == "panel_primary"
        assert obs.source in READONLY_PERCEPTION_SOURCES
        assert isinstance(obs.metadata, MappingProxyType)

        # Mutating caller's dict must not affect the observation.
        source_meta["layer"] = "mutated"
        assert obs.metadata["layer"] == "main"

        with pytest.raises(TypeError):
            obs.metadata["extra"] = "nope"  # type: ignore[index]

    @pytest.mark.parametrize(
        "bad_source",
        ["cdp", "shell", "dom_write", "os_rpc", "keyboard_hook", ""],
    )
    def test_rejects_non_readonly_sources(self, bad_source: str) -> None:
        with pytest.raises(ValueError, match="non_readonly_source"):
            _make_obs(source=bad_source)

    @pytest.mark.parametrize(
        "bad_bbox",
        [
            (1, 2, 3),
            (1, 2, 3, 4, 5),
            (True, 0, 10, 10),
            (0, False, 10, 10),
            (0, 0, float("nan"), 10),
            (0, 0, 10, float("inf")),
            (20, 10, 10, 30),  # x2 < x1
            (10, 30, 20, 10),  # y2 < y1
        ],
    )
    def test_rejects_malformed_bbox(self, bad_bbox: object) -> None:
        with pytest.raises((ValueError, TypeError)):
            _make_obs(bbox=bad_bbox)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad_confidence",
        [True, False, float("nan"), float("inf"), float("-inf"), -0.01, 1.01],
    )
    def test_rejects_invalid_confidence(self, bad_confidence: object) -> None:
        with pytest.raises((ValueError, TypeError)):
            _make_obs(confidence=bad_confidence)  # type: ignore[arg-type]

    @pytest.mark.parametrize("field_name", ["epoch", "captured_at_ms", "ttl_ms"])
    @pytest.mark.parametrize("bad_value", [True, False, -1, 1.5])
    def test_rejects_invalid_int_fields(
        self, field_name: str, bad_value: object
    ) -> None:
        kwargs = {field_name: bad_value}
        with pytest.raises((ValueError, TypeError)):
            _make_obs(**kwargs)  # type: ignore[arg-type]

    @pytest.mark.parametrize("field_name", ["surface_id", "target_key", "digest"])
    @pytest.mark.parametrize("bad_str", ["", "   "])
    def test_rejects_empty_strings(self, field_name: str, bad_str: str) -> None:
        kwargs = {field_name: bad_str}
        with pytest.raises(ValueError):
            _make_obs(**kwargs)  # type: ignore[arg-type]


class TestIngestAndFreshness:
    def test_ingest_accepts_valid_and_enforces_monotonic_epoch(self) -> None:
        sync = StudioWorldStateSync()
        obs1 = _make_obs(epoch=2, captured_at_ms=1_000, ttl_ms=5_000)
        assert sync.ingest_observation(obs1, now_ms=1_500) is True

        # Epoch regression rejected.
        obs_old = _make_obs(epoch=1, captured_at_ms=2_000, ttl_ms=5_000)
        with pytest.raises(ValueError, match="epoch_regression"):
            sync.ingest_observation(obs_old, now_ms=2_500)

        # Advancing epoch accepted.
        obs_new = _make_obs(
            epoch=3, captured_at_ms=2_000, ttl_ms=5_000, source="accessibility"
        )
        assert sync.ingest_observation(obs_new, now_ms=2_500) is True

        fresh = sync.get_fresh_observations(now_ms=2_500)
        assert len(fresh) == 1
        assert fresh[0].epoch == 3
        assert fresh[0].source == "accessibility"

    def test_ingest_rejects_stale_observation(self) -> None:
        sync = StudioWorldStateSync()
        stale_obs = _make_obs(captured_at_ms=1_000, ttl_ms=500)
        with pytest.raises(ValueError, match="stale_observation"):
            sync.ingest_observation(stale_obs, now_ms=1_501)

    def test_get_fresh_observations_filters_surface_and_staleness(self) -> None:
        sync = StudioWorldStateSync()
        sync.ingest_observation(
            _make_obs(
                surface_id="surface_a",
                target_key="t1",
                captured_at_ms=1_000,
                ttl_ms=500,
            ),
            now_ms=1_000,
        )
        sync.ingest_observation(
            _make_obs(
                surface_id="surface_a",
                target_key="t2",
                captured_at_ms=1_000,
                ttl_ms=5_000,
            ),
            now_ms=1_000,
        )
        sync.ingest_observation(
            _make_obs(
                surface_id="surface_b",
                target_key="t3",
                captured_at_ms=1_000,
                ttl_ms=5_000,
            ),
            now_ms=1_000,
        )

        # At t=2000, t1 is stale on surface_a; only t2 remains for surface_a.
        fresh_a = sync.get_fresh_observations("surface_a", now_ms=2_000)
        assert [o.target_key for o in fresh_a] == ["t2"]

        fresh_all = sync.get_fresh_observations(now_ms=2_000)
        assert sorted((o.surface_id, o.target_key) for o in fresh_all) == [
            ("surface_a", "t2"),
            ("surface_b", "t3"),
        ]


class TestHardwareInputLeases:
    @pytest.mark.parametrize("channel", sorted(HARDWARE_INPUT_CHANNELS))
    def test_acquire_valid_hardware_channels(self, channel: str) -> None:
        sync = StudioWorldStateSync()
        lease = sync.acquire_input_lease(
            lease_id=f"lease_{channel}",
            seat_id="seat_1",
            surface_id="surface_alpha",
            input_channel=channel,
            ttl_ms=2_000,
            now_ms=1_000,
        )
        assert isinstance(lease, HardwareInputLease)
        assert lease.input_channel == channel
        assert lease.expires_at_ms == 3_000

    @pytest.mark.parametrize(
        "bypass_channel",
        ["cdp_eval", "os_rpc", "shell_exec", "wm_settext", "dom_click", ""],
    )
    def test_rejects_non_hardware_bypass_channels(self, bypass_channel: str) -> None:
        sync = StudioWorldStateSync()
        with pytest.raises(ValueError, match="non_hardware_input_channel"):
            sync.acquire_input_lease(
                lease_id="lease_bad",
                seat_id="seat_1",
                surface_id="surface_alpha",
                input_channel=bypass_channel,
                ttl_ms=1_000,
                now_ms=1_000,
            )

    def test_cross_seat_conflict_and_same_seat_reacquire(self) -> None:
        sync = StudioWorldStateSync()
        first = sync.acquire_input_lease(
            lease_id="l1",
            seat_id="seat_1",
            surface_id="surface_a",
            input_channel="hardware_pointer",
            ttl_ms=1_000,
            now_ms=1_000,
        )
        assert first.seat_id == "seat_1"

        # Different seat on same surface while active -> conflict.
        with pytest.raises(ValueError, match="lease_conflict"):
            sync.acquire_input_lease(
                lease_id="l2",
                seat_id="seat_2",
                surface_id="surface_a",
                input_channel="hardware_keyboard",
                ttl_ms=1_000,
                now_ms=1_500,
            )

        # Different seat on different surface -> allowed.
        other_surface = sync.acquire_input_lease(
            lease_id="l3",
            seat_id="seat_2",
            surface_id="surface_b",
            input_channel="hardware_keyboard",
            ttl_ms=1_000,
            now_ms=1_500,
        )
        assert other_surface.surface_id == "surface_b"

        # Same seat can re-acquire same surface.
        reacquired = sync.acquire_input_lease(
            lease_id="l4",
            seat_id="seat_1",
            surface_id="surface_a",
            input_channel="hardware_composite",
            ttl_ms=1_000,
            now_ms=1_500,
        )
        assert reacquired.lease_id == "l4"

        # Different seat allowed after expiry.
        after_expiry = sync.acquire_input_lease(
            lease_id="l5",
            seat_id="seat_2",
            surface_id="surface_a",
            input_channel="hardware_pointer",
            ttl_ms=1_000,
            now_ms=2_500,
        )
        assert after_expiry.seat_id == "seat_2"

    def test_renew_release_expire_and_active_lease(self) -> None:
        sync = StudioWorldStateSync()
        initial = sync.acquire_input_lease(
            lease_id="lease_1",
            seat_id="seat_1",
            surface_id="surface_a",
            input_channel="hardware_pointer",
            ttl_ms=1_000,
            now_ms=1_000,
        )

        # Wrong seat cannot renew.
        with pytest.raises(ValueError, match="lease_owner_mismatch"):
            sync.renew_input_lease("lease_1", "seat_2", ttl_ms=2_000, now_ms=1_200)

        # Owner can renew -> extends TTL and bumps epoch.
        renewed = sync.renew_input_lease("lease_1", "seat_1", ttl_ms=2_000, now_ms=1_500)
        assert renewed.expires_at_ms == 3_500
        assert renewed.epoch > initial.epoch

        # Missing lease cannot renew.
        with pytest.raises(ValueError, match="lease_not_found"):
            sync.renew_input_lease("no_such_lease", "seat_1", ttl_ms=1_000, now_ms=1_500)

        # Active lease visible before expiry, None after expiry.
        assert sync.active_lease("surface_a", now_ms=3_000) is not None
        assert sync.active_lease("surface_a", now_ms=3_500) is None

        # Re-acquire two leases for expire_leases and release tests.
        sync.acquire_input_lease(
            lease_id="short",
            seat_id="seat_1",
            surface_id="surface_short",
            input_channel="hardware_keyboard",
            ttl_ms=500,
            now_ms=4_000,
        )
        sync.acquire_input_lease(
            lease_id="long",
            seat_id="seat_2",
            surface_id="surface_long",
            input_channel="hardware_pointer",
            ttl_ms=5_000,
            now_ms=4_000,
        )
        assert sync.expire_leases(now_ms=4_600) == 1
        assert sync.active_lease("surface_short", now_ms=4_600) is None
        assert sync.active_lease("surface_long", now_ms=4_600) is not None

        # Wrong seat cannot release.
        with pytest.raises(ValueError, match="lease_owner_mismatch"):
            sync.release_input_lease("long", "seat_1")

        assert sync.release_input_lease("long", "seat_2") is True
        assert sync.release_input_lease("long", "seat_2") is False


class TestWorldStateSyncIntegration:
    def test_sync_and_bridge_with_world_state_fabric(self, tmp_path: Path) -> None:
        sync = StudioWorldStateSync()
        sync.ingest_observation(
            _make_obs(
                surface_id="surface_a",
                target_key="widget_fresh",
                epoch=1,
                captured_at_ms=1_000,
                ttl_ms=5_000,
                source="hybrid_readonly",
            ),
            now_ms=1_000,
        )
        sync.ingest_observation(
            _make_obs(
                surface_id="surface_a",
                target_key="widget_stale",
                epoch=2,
                captured_at_ms=1_000,
                ttl_ms=500,
                source="visual",
            ),
            now_ms=1_000,
        )
        sync.ingest_observation(
            _make_obs(
                surface_id="surface_b",
                target_key="widget_other",
                epoch=3,
                captured_at_ms=1_000,
                ttl_ms=5_000,
                source="accessibility",
            ),
            now_ms=1_000,
        )

        fabric = WorldStateFabric(storage_dir=tmp_path / "ws")
        try:
            # Opt-in bridge method on WorldStateFabric with surface_id filter.
            receipt = fabric.sync_studio_observations(
                sync, surface_id="surface_a", now_ms=2_000, agent_id="sync_agent"
            )
            assert isinstance(receipt, SyncReceipt)
            assert receipt.synced_count == 1
            assert receipt.rejected_count == 1
            assert receipt.surface_ids == ("surface_a",)
            assert receipt.synced_keys == ("surface_a:widget_fresh",)
            assert "surface_a:widget_stale" in receipt.rejected_reasons

            entry = fabric.lookup("surface_a", "widget_fresh", agent_id="reader")
            assert entry is not None
            assert entry.action_spec["read_only"] is True
            assert entry.action_spec["perception_source"] == "hybrid_readonly"
            assert entry.target_bbox == (10, 20, 110, 80)
            assert math.isclose(entry.confidence, 0.92)

            # Stale observation must not be synced.
            assert fabric.lookup("surface_a", "widget_stale") is None

            # Existing WorldStateFabric / SharedWorldState API remains intact.
            assert SharedWorldState is WorldStateFabric
            manual = fabric.record_discovery(
                "surface_manual",
                "action_confirm",
                (5, 5, 50, 25),
                {"kind": "noop"},
                agent_id="manual_agent",
            )
            assert manual.surface_key == "surface_manual"
            assert fabric.lookup("surface_manual", "action_confirm") is not None
        finally:
            fabric.close()
