"""Comprehensive tests for P34 deterministic per-seat private Chromium profile partitioning."""

from __future__ import annotations

import asyncio
import hashlib
import http.server
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands import browser_farm_v2, parallel_asset_browser
from fractalpus.ghost_hands.browser_farm_v2 import (
    DynamicFarmGovernor,
    LoopbackHTTPFarmBackend,
    PrivateProfilePartitionManager,
    SeatProfilePartition,
    TabJob,
    run_browser_farm_v2,
)
from fractalpus.ghost_hands.parallel_asset_browser import (
    AssetRequest,
    ParallelAssetBrowser,
)


def _start_loopback_server(
    routes: dict[str, tuple[bytes, str]],
) -> tuple[http.server.ThreadingHTTPServer, str, threading.Thread]:
    """Start a local ThreadingHTTPServer serving fixed routes."""

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            entry = routes.get(self.path)
            if entry is None:
                self.send_response(404)
                self.end_headers()
                return
            payload, content_type = entry
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    host, port = server.server_address
    base_url = f"http://{host}:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, base_url, thread


def test_deterministic_128_seat_disjoint_profile_allocation(tmp_path: Path) -> None:
    """Allocate 128 concurrent seats and verify 100% pairwise disjoint paths & args."""
    mgr = PrivateProfilePartitionManager(base_root=tmp_path)
    seat_ids = [f"seat-{i:03d}" for i in range(128)]

    with ThreadPoolExecutor(max_workers=16) as pool:
        partitions: list[SeatProfilePartition] = list(pool.map(mgr.allocate_seat, seat_ids))

    assert len(partitions) == 128
    assert len({p.user_data_dir for p in partitions}) == 128
    assert len({p.download_dir for p in partitions}) == 128
    assert len({p.cache_dir for p in partitions}) == 128
    assert len({p.cookie_jar_path for p in partitions}) == 128
    assert len({p.session_partition_id for p in partitions}) == 128

    for p in partitions:
        args = p.build_chrome_launch_args()
        assert f"--user-data-dir={p.user_data_dir}" in args
        assert f"--disk-cache-dir={p.cache_dir}" in args
        assert "--no-first-run" in args
        assert "--no-default-browser-check" in args

        prefs_path = p.user_data_dir / "Default" / "Preferences"
        assert prefs_path.is_file()
        prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
        assert prefs["download"]["default_directory"] == str(p.download_dir)
        assert prefs["download"]["prompt_for_download"] is False

    # Colliding sanitized names must still produce strictly disjoint directories via hash.
    p_slash = mgr.allocate_seat("seat/1")
    p_colon = mgr.allocate_seat("seat:1")
    assert p_slash.root_dir != p_colon.root_dir
    assert p_slash.user_data_dir != p_colon.user_data_dir
    assert p_slash.download_dir != p_colon.download_dir
    assert p_slash.cache_dir != p_colon.cache_dir
    assert p_slash.cookie_jar_path != p_colon.cookie_jar_path
    assert p_slash.session_partition_id != p_colon.session_partition_id


def test_zero_cross_seat_cookie_and_download_collision_128_seats(tmp_path: Path) -> None:
    """Concurrently write distinct cookie & download payloads across 128 seats with zero leakage."""
    mgr = PrivateProfilePartitionManager(base_root=tmp_path)
    seat_ids = [f"iso-{i:03d}" for i in range(128)]

    def _write_and_verify(seat_id: str) -> tuple[str, bytes, bytes]:
        part = mgr.allocate_seat(seat_id)
        cookie_payload = f"cookie-for-{seat_id}-{part.partition_hash}".encode()
        download_payload = f"download-for-{seat_id}-{part.session_partition_id}".encode()
        part.cookie_jar_path.write_bytes(cookie_payload)
        dl_file = part.download_dir / "artifact.bin"
        dl_file.write_bytes(download_payload)
        return seat_id, cookie_payload, download_payload

    with ThreadPoolExecutor(max_workers=16) as pool:
        expected = {sid: (ck, dl) for sid, ck, dl in pool.map(_write_and_verify, seat_ids)}

    active = mgr.active_seats()
    assert len(active) == 128
    for seat_id, (exp_cookie, exp_download) in expected.items():
        part = active[seat_id]
        assert part.cookie_jar_path.read_bytes() == exp_cookie
        assert (part.download_dir / "artifact.bin").read_bytes() == exp_download


def test_atomic_per_seat_and_bulk_cleanup(tmp_path: Path) -> None:
    """Release a single seat without affecting peers, verify idempotency, and verify bulk/context cleanup."""
    mgr = PrivateProfilePartitionManager(base_root=tmp_path)
    p0 = mgr.allocate_seat("seat-a")
    p1 = mgr.allocate_seat("seat-b")
    p2 = mgr.allocate_seat("seat-c")

    marker_b = p1.download_dir / "keep.txt"
    marker_b.write_text("intact-b", encoding="utf-8")
    marker_c = p2.download_dir / "keep.txt"
    marker_c.write_text("intact-c", encoding="utf-8")

    # Release seat-a: only seat-a's root_dir is removed.
    assert mgr.release_seat("seat-a") is True
    assert not p0.root_dir.exists()
    assert p1.root_dir.exists() and marker_b.read_text(encoding="utf-8") == "intact-b"
    assert p2.root_dir.exists() and marker_c.read_text(encoding="utf-8") == "intact-c"

    # Idempotent second release returns False with no error.
    assert mgr.release_seat("seat-a") is False

    # Bulk cleanup removes all remaining seats.
    cleaned = mgr.cleanup_all()
    assert cleaned == 2
    assert len(mgr.active_seats()) == 0
    assert not p1.root_dir.exists()
    assert not p2.root_dir.exists()

    # Context manager cleans up on exit.
    ctx_root = tmp_path / "ctx"
    with PrivateProfilePartitionManager(base_root=ctx_root) as ctx_mgr:
        ctx_part = ctx_mgr.allocate_seat("ctx-seat")
        assert ctx_part.root_dir.exists()
    assert not ctx_part.root_dir.exists()
    assert len(ctx_mgr.active_seats()) == 0


def test_dynamic_ram_cpu_headroom_governance(tmp_path: Path) -> None:
    """Verify compute_admissible_seats scales dynamically with zero invented static cap."""
    high_ram_bytes = 128 * (1024**3)
    gov_high = DynamicFarmGovernor(
        headroom_probe=lambda: {"ram_available_bytes": high_ram_bytes, "cpu_count": 32},
    )
    mgr_high = PrivateProfilePartitionManager(base_root=tmp_path / "high", governor=gov_high)
    admissible_high, info_high = mgr_high.compute_admissible_seats()
    assert admissible_high > 100
    assert info_high["admissible_concurrency"] == admissible_high

    low_ram_bytes = 1 * (1024**3)
    gov_low = DynamicFarmGovernor(
        headroom_probe=lambda: {"ram_available_bytes": low_ram_bytes, "cpu_count": 2},
    )
    mgr_low = PrivateProfilePartitionManager(base_root=tmp_path / "low", governor=gov_low)
    admissible_low, info_low = mgr_low.compute_admissible_seats()
    assert admissible_low >= 1
    assert admissible_low < admissible_high
    assert info_low["admissible_concurrency"] == admissible_low


def test_parallel_asset_browser_integration(tmp_path: Path) -> None:
    """ParallelAssetBrowser downloads assets with SHA-256 receipts and cleans up all seats."""
    routes = {
        f"/asset_{i}.bin": (f"binary-payload-{i}".encode(), "application/octet-stream")
        for i in range(4)
    }
    server, base_url, _ = _start_loopback_server(routes)
    try:
        mgr = PrivateProfilePartitionManager(base_root=tmp_path / "seats")
        browser = ParallelAssetBrowser(
            output_dir=tmp_path / "out",
            use_chrome=False,
            profile_manager=mgr,
        )
        requests = [
            AssetRequest(
                asset_id=f"asset_{i}",
                name=f"Asset {i}",
                category="test",
                page_url=f"{base_url}/asset_{i}.bin",
                download_url=f"{base_url}/asset_{i}.bin",
                source="loopback",
                expected_license="CC0",
                filename=f"asset_{i}.bin",
            )
            for i in range(4)
        ]
        result = browser.acquire(requests)
        assert len(result.receipts) == 4
        for i, receipt in enumerate(result.receipts):
            assert receipt.status == "downloaded"
            expected_bytes = f"binary-payload-{i}".encode()
            assert receipt.sha256 == hashlib.sha256(expected_bytes).hexdigest()
            assert Path(receipt.local_path).read_bytes() == expected_bytes
        assert len(mgr.active_seats()) == 0
    finally:
        server.shutdown()
        server.server_close()


def test_hyper_parallel_browser_farm_v2_integration(tmp_path: Path) -> None:
    """run_browser_farm_v2 executes jobs against loopback server and cleans up all seat partitions."""
    routes = {
        f"/page_{i}": (f"<html><title>Page {i}</title><body>hello {i}</body></html>".encode(), "text/html")
        for i in range(4)
    }
    server, base_url, _ = _start_loopback_server(routes)
    try:
        mgr = PrivateProfilePartitionManager(base_root=tmp_path / "farm_seats")
        backend = LoopbackHTTPFarmBackend()
        jobs = [TabJob(job_id=f"job-{i}", url=f"{base_url}/page_{i}") for i in range(4)]

        report = asyncio.run(
            run_browser_farm_v2(
                jobs,
                backend=backend,
                profile_manager=mgr,
            )
        )
        assert report.total_jobs == 4
        assert report.completed_count == 4
        assert report.failed_count == 0
        assert len(mgr.active_seats()) == 0
    finally:
        server.shutdown()
        server.server_close()


def test_canon_law_1_and_zero_invented_caps() -> None:
    """Verify forbidden static cap constants and Runtime.evaluate restrictions."""
    farm_src = Path(browser_farm_v2.__file__).read_text(encoding="utf-8")
    asset_src = Path(parallel_asset_browser.__file__).read_text(encoding="utf-8")

    forbidden_cap_patterns = (
        r"\bHARD_CAP_[A-Z0-9_]*\b",
        r"\bMAX_SEATS\b",
        r"\bMAX_PROFILES\b",
        r"\bMAX_TABS\b",
        r"\bMAX_WORKERS\b",
    )
    for pattern in forbidden_cap_patterns:
        assert re.search(pattern, farm_src) is None, f"Forbidden cap pattern {pattern} found in browser_farm_v2.py"
        assert re.search(pattern, asset_src) is None, f"Forbidden cap pattern {pattern} found in parallel_asset_browser.py"

    # Zero Runtime.evaluate in parallel_asset_browser.py.
    assert "Runtime.evaluate" not in asset_src

    # Zero Runtime.evaluate in SeatProfilePartition / PrivateProfilePartitionManager.
    import inspect

    assert "Runtime.evaluate" not in inspect.getsource(SeatProfilePartition)
    assert "Runtime.evaluate" not in inspect.getsource(PrivateProfilePartitionManager)
