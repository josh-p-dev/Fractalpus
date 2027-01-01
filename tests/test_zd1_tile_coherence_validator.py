"""Behavioral tests for ZD1 tile coherence validator and bridge wiring."""

from __future__ import annotations

import json

import pytest

from fractalpus.world_fabric.native_tile_coherence_bridge import (
    evaluate_tile_coherence,
    evaluate_tile_coherence_stdlib,
    validate_tile_coherence_with_state,
)
from fractalpus.world_fabric.tile_coherence_validator import (
    CoherenceValidationResult,
    EvictionReceipt,
    TileCoherenceValidator,
    TileFrameStamp,
)


def _stamp(
    *,
    surface_id: str = "surf-1",
    tile_id: str = "tile-0",
    epoch: int = 1,
    gen: int = 1,
    content_hash: str = "abc123",
    seat_id: str = "seat_a",
    updated_ms: float = 1000,
    ttl_ms: float = 500,
    age_ms: float | None = None,
    force_invalidate: bool = False,
) -> TileFrameStamp:
    return TileFrameStamp(
        surface_id=surface_id,
        tile_id=tile_id,
        epoch=epoch,
        gen=gen,
        content_hash=content_hash,
        seat_id=seat_id,
        updated_ms=updated_ms,
        ttl_ms=ttl_ms,
        age_ms=age_ms,
        force_invalidate=force_invalidate,
    )


def _native_payload(
    *,
    tile_id: str = "tile-0",
    epoch: int = 1,
    gen: int = 1,
    content_hash: str = "abc123",
    updated_ms: int = 1000,
    ttl_ms: int = 500,
    age_ms: int | None = None,
    force_invalidate: bool = False,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "tile_id": tile_id,
        "cache_epoch": epoch,
        "frame_epoch": epoch,
        "cache_gen": gen,
        "frame_gen": gen,
        "cache_hash": content_hash,
        "frame_hash": content_hash,
        "updated_ms": updated_ms,
        "ttl_ms": ttl_ms,
        "force_invalidate": force_invalidate,
    }
    if age_ms is not None:
        payload["age_ms"] = age_ms
    return payload


class TestMonotonicityAndRegression:
    def test_initial_frame_accepted(self) -> None:
        v = TileCoherenceValidator()
        res = v.validate(_stamp(epoch=1, gen=1, content_hash="h1"), now_ms=1050)
        assert isinstance(res, CoherenceValidationResult)
        assert res.ok is True
        assert res.coherent is True
        assert res.action == "hit"
        assert res.reason_codes == ("COHERENT",)
        assert res.prior_epoch is None
        assert res.prior_gen is None
        assert res.evicted is False

    def test_higher_gen_same_epoch_accepted(self) -> None:
        v = TileCoherenceValidator()
        v.validate(_stamp(epoch=2, gen=1, content_hash="h1"), now_ms=1000)
        res = v.validate(_stamp(epoch=2, gen=3, content_hash="h2"), now_ms=1010)
        assert res.ok is True
        assert res.coherent is True
        assert res.action == "hit"
        assert res.reason_codes == ("COHERENT",)
        assert res.prior_epoch == 2
        assert res.prior_gen == 1

    def test_higher_epoch_with_lower_gen_accepted(self) -> None:
        v = TileCoherenceValidator()
        v.validate(_stamp(epoch=1, gen=9, content_hash="h1"), now_ms=1000)
        res = v.validate(_stamp(epoch=2, gen=0, content_hash="h2"), now_ms=1010)
        assert res.ok is True
        assert res.coherent is True
        assert res.action == "hit"
        assert res.reason_codes == ("COHERENT",)
        assert res.prior_epoch == 1
        assert res.prior_gen == 9

    def test_epoch_regression_rejected_and_preserves_state(self) -> None:
        v = TileCoherenceValidator()
        v.validate(_stamp(epoch=3, gen=5, content_hash="h3"), now_ms=1000)
        bad = v.validate(_stamp(epoch=2, gen=99, content_hash="h2"), now_ms=1010)
        assert bad.ok is False
        assert bad.coherent is False
        assert bad.action == "invalidate"
        assert "OUT_OF_ORDER_EPOCH" in bad.reason_codes
        assert "EPOCH_MISMATCH" in bad.reason_codes
        assert bad.prior_epoch == 3
        assert bad.prior_gen == 5

        still_ok = v.validate(_stamp(epoch=3, gen=5, content_hash="h3", seat_id="seat_b"), now_ms=1020)
        assert still_ok.ok is True
        assert still_ok.coherent is True
        assert still_ok.action == "hit"

    def test_gen_regression_same_epoch_rejected_and_preserves_state(self) -> None:
        v = TileCoherenceValidator()
        v.validate(_stamp(epoch=3, gen=5, content_hash="h5"), now_ms=1000)
        bad = v.validate(_stamp(epoch=3, gen=4, content_hash="h4"), now_ms=1010)
        assert bad.ok is False
        assert bad.coherent is False
        assert bad.action == "invalidate"
        assert "OUT_OF_ORDER_GEN" in bad.reason_codes
        assert "STALE_GENERATION" in bad.reason_codes
        assert bad.prior_epoch == 3
        assert bad.prior_gen == 5

        next_ok = v.validate(_stamp(epoch=3, gen=6, content_hash="h6"), now_ms=1020)
        assert next_ok.ok is True
        assert next_ok.coherent is True
        assert next_ok.action == "hit"


class TestStaleTileEviction:
    def test_age_ms_exceeding_ttl_evicts_prior_state(self) -> None:
        v = TileCoherenceValidator()
        v.validate(_stamp(epoch=1, gen=1, ttl_ms=500, updated_ms=1000))
        res = v.validate(_stamp(epoch=1, gen=2, ttl_ms=500, age_ms=501))
        assert res.ok is False
        assert res.coherent is False
        assert res.action == "invalidate"
        assert "TTL_EXPIRED" in res.reason_codes
        assert res.evicted is True
        assert v.get_tile_state("surf-1", "tile-0") is None

    def test_now_minus_updated_exceeding_ttl_evicts_prior_state(self) -> None:
        v = TileCoherenceValidator()
        v.validate(_stamp(epoch=1, gen=1, ttl_ms=500, updated_ms=1000), now_ms=1100)
        res = v.validate(_stamp(epoch=1, gen=2, ttl_ms=500, updated_ms=1000), now_ms=1501)
        assert res.ok is False
        assert res.coherent is False
        assert res.action == "invalidate"
        assert "TTL_EXPIRED" in res.reason_codes
        assert res.evicted is True
        assert v.get_tile_state("surf-1", "tile-0") is None

    def test_explicit_invalidate_returns_receipt_and_missing_returns_none(self) -> None:
        v = TileCoherenceValidator()
        assert v.invalidate("surf-1", "missing-tile", now_ms=2000) is None

        v.validate(_stamp(epoch=2, gen=4, ttl_ms=500, updated_ms=1000), now_ms=1000)
        receipt = v.invalidate("surf-1", "tile-0", reason="MANUAL_DROP", now_ms=1250)
        assert isinstance(receipt, EvictionReceipt)
        assert receipt.surface_id == "surf-1"
        assert receipt.tile_id == "tile-0"
        assert receipt.epoch == 2
        assert receipt.gen == 4
        assert receipt.reason == "MANUAL_DROP"
        assert receipt.evicted_at_ms == 1250
        assert v.get_tile_state("surf-1", "tile-0") is None

    def test_evict_stale_sweeps_only_expired_sorted_by_surface_and_tile(self) -> None:
        v = TileCoherenceValidator()
        v.validate(_stamp(surface_id="surf-b", tile_id="tile-2", updated_ms=1000, ttl_ms=500))
        v.validate(_stamp(surface_id="surf-a", tile_id="tile-9", updated_ms=1000, ttl_ms=400))
        v.validate(_stamp(surface_id="surf-a", tile_id="tile-1", updated_ms=1000, ttl_ms=300))
        v.validate(_stamp(surface_id="surf-c", tile_id="tile-0", updated_ms=1000, ttl_ms=2000))

        receipts = v.evict_stale(now_ms=1500)
        keys = [(r.surface_id, r.tile_id) for r in receipts]
        assert keys == [("surf-a", "tile-1"), ("surf-a", "tile-9")]
        assert v.get_tile_state("surf-a", "tile-1") is None
        assert v.get_tile_state("surf-a", "tile-9") is None
        assert v.get_tile_state("surf-b", "tile-2") is not None
        assert v.get_tile_state("surf-c", "tile-0") is not None

    def test_force_invalidate_fails_closed_and_evicts(self) -> None:
        v = TileCoherenceValidator()
        v.validate(_stamp(epoch=1, gen=1, content_hash="h1"), now_ms=1000)
        res = v.validate(_stamp(epoch=1, gen=2, content_hash="h2", force_invalidate=True), now_ms=1010)
        assert res.ok is False
        assert res.coherent is False
        assert res.action == "invalidate"
        assert "FORCE_INVALIDATE" in res.reason_codes
        assert res.evicted is True
        assert v.get_tile_state("surf-1", "tile-0") is None


class TestCrossSeatConsistency:
    def test_matching_hash_across_seats_stays_coherent(self) -> None:
        v = TileCoherenceValidator()
        r1 = v.validate(_stamp(epoch=1, gen=1, content_hash="same", seat_id="seat_a"), now_ms=1000)
        r2 = v.validate(_stamp(epoch=1, gen=1, content_hash="same", seat_id="seat_b"), now_ms=1010)
        assert r1.ok is True and r1.coherent is True and r1.action == "hit"
        assert r2.ok is True and r2.coherent is True and r2.action == "hit"
        assert r2.reason_codes == ("COHERENT",)
        assert r2.conflicting_seats == ()

    def test_digest_mismatch_across_seats_fails_closed_and_newer_gen_recovers(self) -> None:
        v = TileCoherenceValidator()
        v.validate(_stamp(epoch=1, gen=1, content_hash="hash_a", seat_id="seat_a"), now_ms=1000)
        conflict = v.validate(_stamp(epoch=1, gen=1, content_hash="hash_b", seat_id="seat_b"), now_ms=1010)
        assert conflict.coherent is False
        assert conflict.action == "invalidate"
        assert "CROSS_SEAT_DIGEST_CONFLICT" in conflict.reason_codes
        assert len(conflict.conflicting_seats) >= 2

        recovered = v.validate(_stamp(epoch=1, gen=2, content_hash="hash_c", seat_id="seat_a"), now_ms=1020)
        assert recovered.ok is True
        assert recovered.coherent is True
        assert recovered.action == "hit"
        assert recovered.reason_codes == ("COHERENT",)


class TestInputValidation:
    @pytest.mark.parametrize("bad_id", ["", "   ", "\t\n"])
    def test_empty_or_whitespace_ids_rejected(self, bad_id: str) -> None:
        v = TileCoherenceValidator()
        for kwargs in (
            {"surface_id": bad_id},
            {"tile_id": bad_id},
            {"seat_id": bad_id},
        ):
            res = v.validate(_stamp(**kwargs))
            assert res.ok is False
            assert res.coherent is False
            assert res.action == "invalidate"

    @pytest.mark.parametrize("bad_hash", ["", "   ", "abc def", "hash\n"])
    def test_invalid_content_hash_rejected(self, bad_hash: str) -> None:
        v = TileCoherenceValidator()
        res = v.validate(_stamp(content_hash=bad_hash))
        assert res.ok is False
        assert res.coherent is False
        assert res.action == "invalidate"

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"epoch": True},
            {"epoch": False},
            {"gen": True},
            {"gen": False},
            {"ttl_ms": True},
            {"age_ms": False},
            {"updated_ms": True},
        ],
    )
    def test_bool_disguised_as_int_rejected(self, kwargs: dict[str, object]) -> None:
        v = TileCoherenceValidator()
        res = v.validate(_stamp(**kwargs))  # type: ignore[arg-type]
        assert res.ok is False
        assert res.coherent is False
        assert res.action == "invalidate"

    def test_bool_now_ms_rejected(self) -> None:
        v = TileCoherenceValidator()
        res = v.validate(_stamp(), now_ms=True)
        assert res.ok is False
        assert res.coherent is False
        assert res.action == "invalidate"

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"epoch": -1},
            {"gen": -1},
            {"ttl_ms": -10},
            {"age_ms": -1},
            {"updated_ms": -5},
        ],
    )
    def test_negative_numeric_fields_rejected(self, kwargs: dict[str, object]) -> None:
        v = TileCoherenceValidator()
        res = v.validate(_stamp(**kwargs))  # type: ignore[arg-type]
        assert res.ok is False
        assert res.coherent is False
        assert res.action == "invalidate"

    def test_negative_now_ms_rejected(self) -> None:
        v = TileCoherenceValidator()
        res = v.validate(_stamp(), now_ms=-1)
        assert res.ok is False
        assert res.coherent is False
        assert res.action == "invalidate"

    @pytest.mark.parametrize("bad_float", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_floats_rejected(self, bad_float: float) -> None:
        v = TileCoherenceValidator()
        for kwargs in (
            {"updated_ms": bad_float},
            {"ttl_ms": bad_float},
            {"age_ms": bad_float},
        ):
            res = v.validate(_stamp(**kwargs))
            assert res.ok is False
            assert res.coherent is False
            assert res.action == "invalidate"

        res_now = v.validate(_stamp(), now_ms=bad_float)
        assert res_now.ok is False
        assert res_now.coherent is False
        assert res_now.action == "invalidate"

    def test_non_bool_force_invalidate_rejected(self) -> None:
        v = TileCoherenceValidator()
        res = v.validate(_stamp(force_invalidate="yes"))  # type: ignore[arg-type]
        assert res.ok is False
        assert res.coherent is False
        assert res.action == "invalidate"

    def test_invalidate_and_evict_stale_raise_on_bad_args(self) -> None:
        v = TileCoherenceValidator()
        with pytest.raises(ValueError):
            v.invalidate("", "tile-0")
        with pytest.raises(ValueError):
            v.invalidate("surf-1", "   ")
        with pytest.raises(ValueError):
            v.invalidate("surf-1", "tile-0", now_ms=-1)
        with pytest.raises(ValueError):
            v.invalidate("surf-1", "tile-0", now_ms=True)
        with pytest.raises(ValueError):
            v.evict_stale(now_ms=-5)
        with pytest.raises(ValueError):
            v.evict_stale(now_ms=float("nan"))
        with pytest.raises(ValueError):
            v.evict_stale(now_ms=False)


class TestBridgeIntegrationAndDefensiveCopies:
    def test_stdlib_and_missing_binary_backward_compatible(self) -> None:
        payload = _native_payload(epoch=1, gen=2, content_hash="deadbeef")
        stdlib_res = evaluate_tile_coherence_stdlib(payload)
        bridge_res = evaluate_tile_coherence(payload, binary_path="__missing__")
        assert stdlib_res["ok"] is True
        assert stdlib_res["coherent"] is True
        assert stdlib_res["action"] == "hit"
        assert bridge_res["ok"] == stdlib_res["ok"]
        assert bridge_res["coherent"] == stdlib_res["coherent"]
        assert bridge_res["action"] == stdlib_res["action"]
        assert bridge_res["reason_codes"] == stdlib_res["reason_codes"]

    def test_validate_with_state_accepts_then_rejects_rollback(self) -> None:
        v = TileCoherenceValidator()
        first = validate_tile_coherence_with_state(
            _native_payload(epoch=1, gen=5, content_hash="h5"),
            validator=v,
            surface_id="surf-1",
            seat_id="seat_a",
            now_ms=1000,
            binary_path="__missing__",
        )
        assert first["ok"] is True
        assert first["coherent"] is True
        assert first["action"] == "hit"
        assert first["state_validation"] is not None

        rollback = validate_tile_coherence_with_state(
            _native_payload(epoch=1, gen=4, content_hash="h4"),
            validator=v,
            surface_id="surf-1",
            seat_id="seat_a",
            now_ms=1010,
            binary_path="__missing__",
        )
        assert rollback["ok"] is False
        assert rollback["coherent"] is False
        assert rollback["action"] == "invalidate"
        assert "STALE_GENERATION" in rollback["reason_codes"]

    def test_validate_with_state_rejects_cross_seat_conflict(self) -> None:
        v = TileCoherenceValidator()
        validate_tile_coherence_with_state(
            _native_payload(epoch=2, gen=1, content_hash="hash_1"),
            validator=v,
            surface_id="surf-1",
            seat_id="seat_a",
            now_ms=1000,
            binary_path="__missing__",
        )
        conflict = validate_tile_coherence_with_state(
            _native_payload(epoch=2, gen=1, content_hash="hash_2"),
            validator=v,
            surface_id="surf-1",
            seat_id="seat_b",
            now_ms=1010,
            binary_path="__missing__",
        )
        assert conflict["coherent"] is False
        assert conflict["action"] == "invalidate"
        assert "CROSS_SEAT_DIGEST_CONFLICT" in conflict["reason_codes"]

    def test_validate_with_state_rejects_malformed_json(self) -> None:
        res = validate_tile_coherence_with_state(
            "{not valid json",
            binary_path="__missing__",
        )
        assert res["ok"] is False
        assert res["coherent"] is False
        assert res["action"] == "invalidate"
        assert "MALFORMED_INPUT" in res["reason_codes"]
        assert res["state_validation"] is None

    def test_validate_with_state_accepts_json_string(self) -> None:
        raw = json.dumps(_native_payload(epoch=1, gen=1, content_hash="h1"))
        res = validate_tile_coherence_with_state(raw, binary_path="__missing__")
        assert res["ok"] is True
        assert res["coherent"] is True
        assert res["action"] == "hit"

    def test_snapshot_and_get_tile_state_return_defensive_copies(self) -> None:
        v = TileCoherenceValidator()
        v.validate(_stamp(epoch=1, gen=2, content_hash="orig"), now_ms=1000)

        state = v.get_tile_state("surf-1", "tile-0")
        assert state is not None
        state["epoch"] = 999
        state["gen"] = 999
        if "seat_hashes" in state and isinstance(state["seat_hashes"], dict):
            state["seat_hashes"]["seat_a"] = "corrupted"

        snap = v.snapshot()
        snap["tile_count"] = 0
        if "tiles" in snap and isinstance(snap["tiles"], dict):
            snap["tiles"].clear()

        fresh = v.get_tile_state("surf-1", "tile-0")
        assert fresh is not None
        assert fresh["epoch"] == 1
        assert fresh["gen"] == 2
        if "seat_hashes" in fresh and isinstance(fresh["seat_hashes"], dict):
            assert fresh["seat_hashes"]["seat_a"] == "orig"
        assert v.snapshot()["tile_count"] == 1
