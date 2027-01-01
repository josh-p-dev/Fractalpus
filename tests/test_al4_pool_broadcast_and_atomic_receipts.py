"""Regression tests for [AL-4] #8005: pool broadcast isolation, hdesk thread-safety, and atomic receipts."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from pathlib import Path

from fractalpus.desktop_pool.chrome_profile_pool import ChromeProfilePool
from fractalpus.desktop_pool.live_hdesk_scaling_proof import WindowsHiddenDesktopBackend
from fractalpus.desktop_pool.seat_fabric_supervisor import (
    DirtyTileBroadcastReceipt,
    SeatFabricSupervisor,
)
from fractalpus.smartscripts.ops_pack import run_podcast_compile
from fractalpus.world_fabric.superlinear_roi_receipt import (
    build_superlinear_roi_receipt,
    write_roi_receipt,
)


@dataclass
class _HealthyDecision:
    admitted: bool = True
    action: str = "admit"
    reason: str = "headroom_ok"
    retry_after_seconds: float = 0.0
    lease_id: str | None = None


class _HealthyHeadroomBroker:
    def __init__(self) -> None:
        self._seq = 0
        self.released: list[str] = []

    def request_admission(
        self,
        *,
        workspace: str,
        provider: str | None = None,
        wait_age_seconds: float = 0.0,
        acquire_lease: bool = True,
    ) -> _HealthyDecision:
        _ = (workspace, provider, wait_age_seconds, acquire_lease)
        self._seq += 1
        return _HealthyDecision(lease_id=f"hl-{self._seq}")

    def release_lease(self, lease_id: str) -> None:
        self.released.append(lease_id)


def _make_supervisor(tmp_path: Path) -> SeatFabricSupervisor:
    pool = ChromeProfilePool(
        profile_root=tmp_path / "profiles",
        headroom_broker=_HealthyHeadroomBroker(),  # type: ignore[arg-type]
    )
    return SeatFabricSupervisor(profile_pool=pool)


def test_broadcast_invalidation_isolates_failing_listener_and_finalizes_log(
    tmp_path: Path,
) -> None:
    supervisor = _make_supervisor(tmp_path)
    healthy_calls: list[DirtyTileBroadcastReceipt] = []

    def _failing_listener(_receipt: DirtyTileBroadcastReceipt) -> None:
        raise RuntimeError("listener exploded")

    supervisor.register_invalidation_listener("seat-bad", _failing_listener)
    supervisor.register_invalidation_listener("seat-good", healthy_calls.append)

    receipt = supervisor.broadcast_invalidation(0, 0, 32, 32, reason="tile_dirty")

    assert len(healthy_calls) == 1
    assert "seat-good" in receipt.notified_seat_ids
    assert "seat-bad" not in receipt.notified_seat_ids
    assert "seat-bad" in receipt.failed_seat_ids
    assert len(receipt.listener_errors) == 1
    err_seat_id, err_msg = receipt.listener_errors[0]
    assert err_seat_id == "seat-bad"
    assert "RuntimeError" in err_msg
    assert "listener exploded" in err_msg

    serialized = receipt.to_dict()
    assert serialized["notified_seat_ids"] == ["seat-good"]
    assert serialized["failed_seat_ids"] == ["seat-bad"]
    assert serialized["listener_errors"] == {"seat-bad": err_msg}

    logged = supervisor.pull_invalidation_events("seat-good", since_seq=0)
    assert len(logged) == 1
    assert logged[0] == receipt
    assert logged[0].notified_seat_ids == ("seat-good",)
    assert logged[0].failed_seat_ids == ("seat-bad",)

    supervisor.teardown_all()


def test_windows_hdesk_list_desktops_returns_consistent_snapshots_concurrently() -> None:
    backend = WindowsHiddenDesktopBackend()
    errors: list[Exception] = []
    stop = threading.Event()
    snapshots: list[tuple[str, ...]] = []

    def _mutator() -> None:
        idx = 0
        try:
            while not stop.is_set():
                key = f"desktop-{idx % 16}"
                with backend._lock:
                    if key in backend._handles:
                        del backend._handles[key]
                    else:
                        backend._handles[key] = idx
                idx += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def _reader() -> None:
        try:
            for _ in range(200):
                snap = backend.list_desktops()
                assert isinstance(snap, tuple)
                snapshots.append(snap)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    mutator = threading.Thread(target=_mutator)
    readers = [threading.Thread(target=_reader) for _ in range(4)]
    mutator.start()
    for t in readers:
        t.start()
    for t in readers:
        t.join(timeout=5.0)
    stop.set()
    mutator.join(timeout=5.0)

    assert not errors
    assert len(snapshots) == 800


def test_write_roi_receipt_writes_valid_json_without_tmp_leftovers(tmp_path: Path) -> None:
    receipt = build_superlinear_roi_receipt(
        [
            (
                2,
                {
                    "total_lookups": 100,
                    "hits": 40,
                    "stale_read_faults": 0,
                    "cross_agent_reuse_hits": 20,
                    "solo_hits": 20,
                    "unique_keys": 60,
                    "bytes_served": 1000,
                    "cold_baseline_bytes": 2000,
                    "total_latency_ms": 50.0,
                    "total_cold_latency_ms": 200.0,
                    "total_cost_usd": 0.0,
                    "total_cold_cost_usd": 0.1,
                },
            ),
            (
                10,
                {
                    "total_lookups": 100,
                    "hits": 90,
                    "stale_read_faults": 0,
                    "cross_agent_reuse_hits": 80,
                    "solo_hits": 10,
                    "unique_keys": 20,
                    "bytes_served": 2000,
                    "cold_baseline_bytes": 10000,
                    "total_latency_ms": 10.0,
                    "total_cold_latency_ms": 1000.0,
                    "total_cost_usd": 0.0,
                    "total_cold_cost_usd": 0.5,
                },
            ),
        ],
        prefer_native=False,
    )
    out_path = tmp_path / "roi" / "receipt.json"
    written = write_roi_receipt(receipt, out_path)

    assert written == out_path
    assert out_path.exists()
    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert data["schema_version"] == receipt.schema_version
    assert data["receipt_digest"] == receipt.receipt_digest
    assert list(out_path.parent.glob("*.tmp")) == []


def test_run_podcast_compile_writes_valid_json_without_tmp_leftovers(tmp_path: Path) -> None:
    out_path = tmp_path / "podcast" / "cues.json"
    sample_md = "**Host**: Welcome to the show.\n\n**Guest**: Glad to be here.\n"

    result = run_podcast_compile(text=sample_md, output_path=out_path, min_minutes=1)

    assert result["ok"] is True
    assert result["output_path"] == str(out_path)
    assert out_path.exists()
    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert data["ok"] is True
    assert data["delegated_to"] == "fractalpus.podcast.pipeline.compile_cues"
    assert list(out_path.parent.glob("*.tmp")) == []
