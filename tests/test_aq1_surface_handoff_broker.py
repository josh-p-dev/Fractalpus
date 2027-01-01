"""Behavioral tests for AQ-1 SurfaceHandoffBroker and MultiSeatCoherenceBroker wiring."""

from __future__ import annotations

import json
import math
import threading
from pathlib import Path

import pytest

from fractalpus.world_fabric.multi_seat_coherence_broker import (
    MultiSeatCoherenceBroker,
)
from fractalpus.world_fabric.surface_handoff_broker import (
    SurfaceHandoffBroker,
    ViewportGeometry,
)


def _sample_viewport(
    box: tuple[float, float, float, float] = (0.0, 0.0, 1280.0, 720.0),
    dpi: float = 96.0,
) -> ViewportGeometry:
    return ViewportGeometry(box=box, origin=(0.0, 0.0), dpi=dpi, frame="client", space="physical")


def test_coherent_round_trip_preserves_identity_geometry_context_and_provenance(
    tmp_path: Path,
) -> None:
    receipt_file = tmp_path / "handoff_receipt.json"
    clock_val = [100.0]
    broker = SurfaceHandoffBroker(clock=lambda: clock_val[0], receipt_path=receipt_file)

    initial_ctx = {"doc_id": "d-42", "nested": {"tab": "overview"}}
    state0 = broker.register_surface(
        "surf-alpha",
        "browser",
        "seat-b1",
        _sample_viewport(),
        grounding_context=initial_ctx,
        epoch=1,
    )
    # Caller mutation must not leak into broker state.
    initial_ctx["nested"]["tab"] = "mutated"
    assert broker.get_state("surf-alpha") is not None
    assert broker.get_state("surf-alpha").grounding_context["nested"]["tab"] == "overview"
    assert state0.epoch == 1

    clock_val[0] = 101.5
    r1 = broker.handoff(
        "surf-alpha",
        "desktop",
        "seat-d1",
        expected_surface_id="surf-alpha",
        expected_epoch=1,
    )
    assert r1.ok is True
    assert r1.stale_dropped is False
    assert r1.focus_stolen is False
    assert r1.source_surface_kind == "browser"
    assert r1.target_surface_kind == "desktop"
    assert r1.source_seat_id == "seat-b1"
    assert r1.target_seat_id == "seat-d1"
    assert r1.epoch == 2
    assert r1.receipt_path == str(receipt_file)

    persisted = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert persisted["ok"] is True
    assert persisted["focus_stolen"] is False
    assert persisted["logical_surface_id"] == "surf-alpha"
    assert persisted["epoch"] == 2
    assert persisted["provenance"]["source_surface_kind"] == "browser"
    assert persisted["provenance"]["target_surface_kind"] == "desktop"

    clock_val[0] = 103.0
    r2 = broker.handoff(
        "surf-alpha",
        "browser",
        "seat-b2",
        expected_surface_id="surf-alpha",
        expected_epoch=2,
        viewport=_sample_viewport(box=(10.0, 20.0, 1010.0, 720.0), dpi=144.0),
    )
    assert r2.ok is True
    assert r2.epoch == 3
    final_state = broker.get_state("surf-alpha")
    assert final_state is not None
    assert final_state.surface_kind == "browser"
    assert final_state.seat_id == "seat-b2"
    assert final_state.viewport.dpi == 144.0
    assert final_state.grounding_context["nested"]["tab"] == "overview"
    assert len(final_state.provenance_chain) == 2


def test_fail_closed_rejections_do_not_corrupt_state() -> None:
    broker = SurfaceHandoffBroker(clock=lambda: 10.0)
    broker.register_surface(
        "surf-1",
        "browser",
        "seat-1",
        _sample_viewport(),
        grounding_context={"k": "v"},
        epoch=5,
    )

    mismatch = broker.handoff(
        "surf-1",
        "desktop",
        "seat-2",
        expected_surface_id="surf-WRONG",
        expected_epoch=5,
    )
    assert mismatch.ok is False
    assert mismatch.stale_dropped is True
    assert mismatch.error == "SURFACE_ID_MISMATCH"

    stale = broker.handoff(
        "surf-1",
        "desktop",
        "seat-2",
        expected_surface_id="surf-1",
        expected_epoch=4,
    )
    assert stale.ok is False
    assert stale.stale_dropped is True
    assert stale.error == "STALE_EPOCH"

    unknown = broker.handoff(
        "surf-missing",
        "desktop",
        "seat-2",
        expected_surface_id="surf-missing",
        expected_epoch=0,
    )
    assert unknown.ok is False
    assert unknown.stale_dropped is True
    assert unknown.error == "UNKNOWN_SURFACE"

    state = broker.get_state("surf-1")
    assert state is not None
    assert state.epoch == 5
    assert state.surface_kind == "browser"
    assert state.seat_id == "seat-1"


@pytest.mark.parametrize(
    ("box", "dpi"),
    [
        ((100.0, 0.0, 50.0, 100.0), 96.0),
        ((0.0, 0.0, 0.0, 100.0), 96.0),
        ((0.0, 0.0, math.nan, 100.0), 96.0),
        ((0.0, 0.0, 100.0, 100.0), 0.0),
        ((0.0, 0.0, 100.0, 100.0), math.inf),
    ],
)
def test_invalid_viewport_geometry_rejected(
    box: tuple[float, float, float, float], dpi: float
) -> None:
    with pytest.raises(ValueError):
        ViewportGeometry(box=box, dpi=dpi)


def test_invalid_ids_and_surface_kind_rejected() -> None:
    broker = SurfaceHandoffBroker()
    with pytest.raises(ValueError):
        broker.register_surface("", "browser", "seat-1", _sample_viewport())
    with pytest.raises(ValueError):
        broker.register_surface("s1", "terminal", "seat-1", _sample_viewport())
    with pytest.raises(ValueError):
        broker.register_surface("s1", "browser", "   ", _sample_viewport())


def test_multi_seat_coherence_broker_live_wiring_and_epoch_fencing() -> None:
    broker = MultiSeatCoherenceBroker(clock=lambda: 50.0)
    assert isinstance(broker.handoff_broker, SurfaceHandoffBroker)

    broker.handoff_broker.register_surface(
        "surf-main",
        "browser",
        "seat-a",
        _sample_viewport(),
        epoch=1,
    )
    ok_receipt = broker.handoff_surface(
        "surf-main",
        "desktop",
        "seat-b",
        expected_surface_id="surf-main",
        expected_epoch=1,
    )
    assert ok_receipt.ok is True
    assert ok_receipt.focus_stolen is False
    assert broker.current_epoch("surf-main") == 2

    stale_receipt = broker.handoff_surface(
        "surf-main",
        "browser",
        "seat-c",
        expected_surface_id="surf-main",
        expected_epoch=1,
    )
    assert stale_receipt.ok is False
    assert stale_receipt.stale_dropped is True
    assert broker.snapshot().stale_epoch_drops == 1

    replay_events = broker.replay_debugger.transitions()
    handoff_events = [e for e in replay_events if e.kind == "surface_handoff"]
    assert len(handoff_events) == 2


def test_concurrent_handoffs_monotonic_fencing() -> None:
    broker = SurfaceHandoffBroker()
    broker.register_surface("surf-c", "browser", "seat-0", _sample_viewport(), epoch=0)

    results: list[bool] = []
    lock = threading.Lock()

    def _attempt(idx: int) -> None:
        r = broker.handoff(
            "surf-c",
            "desktop" if idx % 2 == 0 else "browser",
            f"seat-{idx}",
            expected_surface_id="surf-c",
            expected_epoch=0,
        )
        with lock:
            results.append(r.ok)

    threads = [threading.Thread(target=_attempt, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sum(results) == 1
    assert broker.get_state("surf-c").epoch == 1
