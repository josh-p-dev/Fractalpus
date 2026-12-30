"""P41-2 tests: Multi-profile private Chrome tab-group broker & parallel asset acquisition."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Any

import pytest

import fractalpus.ghost_hands.pool_scheduler as pool_scheduler_mod
from fractalpus.ghost_hands.browser_executor import (
    AssetAcquisitionResult,
    AssetAcquisitionTask,
    BrowserExecutor,
    BrowserExecutorConfig,
)
from fractalpus.ghost_hands.real_browser_bridge import (
    BridgeError,
    CanonLawViolationError,
    MultiProfileTabGroupBroker,
    PermissionDeniedError,
    assert_download_sha256,
    enforce_canon_law_1_mutation,
    validate_local_capture_path,
    verify_download_sha256,
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# 1. Isolated N-Profile Tab-Group Brokerage & Disjoint Lease Enforcement
# ---------------------------------------------------------------------------


def test_broker_acquire_lease_and_batch_are_isolated_and_disjoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    captures_root = (ops_dir / "captures").resolve()

    monkeypatch.setattr(
        pool_scheduler_mod,
        "probe_live_host_headroom",
        lambda: {
            "cpu_count": 16,
            "ram_available_bytes": 16 * 1024 * 1024 * 1024,
        },
    )

    broker = MultiProfileTabGroupBroker(ops_dir=ops_dir)
    batch = broker.acquire_batch(4, owner_prefix="asset-worker")
    assert len(batch) == 4

    profile_dirs = {lease.profile_dir for lease in batch}
    tab_group_ids = {lease.tab_group_id for lease in batch}
    capture_dirs = {lease.capture_dir for lease in batch}
    lease_ids = {lease.lease_id for lease in batch}

    assert len(profile_dirs) == 4
    assert len(tab_group_ids) == 4
    assert len(capture_dirs) == 4
    assert len(lease_ids) == 4

    for lease in batch:
        cap_path = Path(lease.capture_dir).resolve()
        assert cap_path.is_relative_to(captures_root)
        assert cap_path != captures_root
        assert cap_path.exists()
        assert Path(lease.profile_dir).exists()

    assert broker.release_all() == 4
    assert broker.active_leases() == []


def test_broker_rejects_duplicate_profile_or_tab_group_until_released(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    broker = MultiProfileTabGroupBroker(ops_dir=ops_dir)

    lease = broker.acquire_lease(
        "prof-alpha",
        owner_id="owner-1",
        tab_group_id="tg-alpha",
    )

    with pytest.raises(BridgeError):
        broker.acquire_lease("prof-alpha", owner_id="owner-2", tab_group_id="tg-beta")

    with pytest.raises(BridgeError):
        broker.acquire_lease("prof-beta", owner_id="owner-3", tab_group_id="tg-alpha")

    assert broker.release_lease(lease.lease_id) is True

    reacquired = broker.acquire_lease(
        "prof-alpha",
        owner_id="owner-4",
        tab_group_id="tg-alpha",
    )
    assert reacquired.profile_id == "prof-alpha"
    assert reacquired.tab_group_id == "tg-alpha"
    assert broker.release_lease(reacquired.lease_id) is True


# ---------------------------------------------------------------------------
# 2. Strict Git-Ignored Local Capture Rail Enforcement
# ---------------------------------------------------------------------------


def test_validate_local_capture_path_accepts_inside_and_rejects_outside_and_traversal(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    valid_target = ops_dir / "captures" / "lease-1" / "frame.png"
    resolved = validate_local_capture_path(valid_target, ops_dir=ops_dir)
    assert resolved == valid_target.resolve()

    outside = tmp_path / "outside.png"
    with pytest.raises(PermissionDeniedError):
        validate_local_capture_path(outside, ops_dir=ops_dir)

    traversal = ops_dir / "captures" / ".." / "escape.png"
    with pytest.raises(PermissionDeniedError):
        validate_local_capture_path(traversal, ops_dir=ops_dir)

    with pytest.raises(PermissionDeniedError):
        validate_local_capture_path(ops_dir / "captures", ops_dir=ops_dir)


# ---------------------------------------------------------------------------
# 3. Canon Law 1 Hard-Ban Rejection & Genuine Hardware-Input Dispatch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "banned_token",
    [
        "Runtime.evaluate",
        "cdp_runtime_evaluate",
        "urllib",
        "curl",
        "requests",
        "WM_SETTEXT",
        "rpc_bypass",
        "osc_bypass",
    ],
)
def test_canon_law_1_rejects_banned_mechanisms_and_dispatch(
    tmp_path: Path,
    banned_token: str,
) -> None:
    with pytest.raises(CanonLawViolationError):
        enforce_canon_law_1_mutation(banned_token, action="mouse_click")

    broker = MultiProfileTabGroupBroker(ops_dir=tmp_path / ".ops")
    lease = broker.acquire_lease("prof-ban", owner_id="ban-test")
    try:
        with pytest.raises(CanonLawViolationError):
            broker.dispatch_hardware_mutation(
                lease.lease_id,
                action="mouse_click",
                mechanism=banned_token,
            )
    finally:
        broker.release_lease(lease.lease_id)


@pytest.mark.parametrize(
    "action",
    [
        "mouse_move",
        "mouse_click",
        "keyboard_type",
        "mouse_scroll",
        "key_combo",
    ],
)
def test_canon_law_1_accepts_hardware_actions_and_invokes_dispatcher(
    tmp_path: Path,
    action: str,
) -> None:
    normalized = enforce_canon_law_1_mutation("os_hardware_input", action=action)
    assert normalized == action

    recorded: list[dict[str, Any]] = []

    def _dispatcher(action_name: Any = None, params: Any = None, **kwargs: Any) -> dict[str, Any]:
        event = {"action": action_name, "params": params, "kwargs": kwargs}
        recorded.append(event)
        return {"ok": True}

    broker = MultiProfileTabGroupBroker(ops_dir=tmp_path / ".ops")
    lease = broker.acquire_lease(f"prof-{action}", owner_id="hw-test")
    try:
        receipt = broker.dispatch_hardware_mutation(
            lease.lease_id,
            action=action,
            params={"x": 120, "y": 240},
            hardware_dispatcher=_dispatcher,
        )
        assert receipt["dispatched"] is True
        assert receipt["canon_law_1_verified"] is True
        assert len(recorded) == 1
    finally:
        broker.release_lease(lease.lease_id)


# ---------------------------------------------------------------------------
# 4. Fail-Closed SHA-256 Download Verification (Active Scar scar-108ed97259cb)
# ---------------------------------------------------------------------------


def test_verify_download_sha256_valid_file_passes(tmp_path: Path) -> None:
    payload = b"real-asset-bytes-for-p41-2"
    asset_file = tmp_path / "asset.bin"
    asset_file.write_bytes(payload)
    expected = _sha256_bytes(payload)

    res = verify_download_sha256(asset_file, expected)
    assert res["ok"] is True
    assert res["verified"] is True
    assert res["actual_sha256"] == expected
    assert res["error"] is None

    asserted = assert_download_sha256(asset_file, expected.upper())
    assert asserted["verified"] is True


@pytest.mark.parametrize(
    "bad_digest",
    [
        "",
        None,
        "   ",
        "not-a-hash",
        "0" * 64,
    ],
)
def test_verify_download_sha256_fails_closed_on_bad_or_missing_digest(
    tmp_path: Path,
    bad_digest: str | None,
) -> None:
    asset_file = tmp_path / "asset.bin"
    asset_file.write_bytes(b"real-payload")

    res = verify_download_sha256(asset_file, bad_digest)
    assert res["ok"] is False
    assert res["verified"] is False
    assert res["error"]

    with pytest.raises(BridgeError):
        assert_download_sha256(asset_file, bad_digest)


def test_verify_download_sha256_fails_closed_on_missing_file(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist.bin"
    digest = _sha256_bytes(b"anything")

    res = verify_download_sha256(missing, digest)
    assert res["ok"] is False
    assert res["verified"] is False
    assert res["error"]

    with pytest.raises(BridgeError):
        assert_download_sha256(missing, digest)


# ---------------------------------------------------------------------------
# 5. RAM/CPU-Governed Scaling (Zero Invented Caps)
# ---------------------------------------------------------------------------


def test_broker_compute_headroom_capacity_scales_with_live_headroom(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = MultiProfileTabGroupBroker(
        ops_dir=tmp_path / ".ops",
        per_profile_ram_mb=256.0,
    )

    monkeypatch.setattr(
        pool_scheduler_mod,
        "probe_live_host_headroom",
        lambda: {
            "cpu_count": 64,
            "ram_available_bytes": 64 * 1024 * 1024 * 1024,
        },
    )

    assert broker.compute_headroom_capacity(0) == 0
    high_cap = broker.compute_headroom_capacity(80)
    assert high_cap > 50
    assert high_cap == 80

    monkeypatch.setattr(
        pool_scheduler_mod,
        "probe_live_host_headroom",
        lambda: {
            "cpu_count": 4,
            "ram_available_bytes": 1024 * 1024 * 1024,
        },
    )

    low_cap = broker.compute_headroom_capacity(80)
    assert 1 <= low_cap < high_cap


# ---------------------------------------------------------------------------
# 6. Live BrowserExecutor.acquire_parallel_assets + Broker Integration
# ---------------------------------------------------------------------------


def test_browser_executor_acquire_parallel_assets_integration(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    good_bytes = b"verified-asset-content"
    good_file = tmp_path / "good.bin"
    good_file.write_bytes(good_bytes)
    good_sha = _sha256_bytes(good_bytes)

    bad_file = tmp_path / "bad.bin"
    bad_file.write_bytes(b"corrupted-asset-content")
    wrong_sha = "a" * 64

    recorded_events: list[dict[str, Any]] = []

    def _hw_dispatcher(action_name: Any = None, params: Any = None, **kwargs: Any) -> dict[str, Any]:
        recorded_events.append({"action": action_name, "params": params, "kwargs": kwargs})
        return {"ok": True}

    config = BrowserExecutorConfig(ops_dir=ops_dir)
    executor = BrowserExecutor(config=config)
    broker = MultiProfileTabGroupBroker(ops_dir=ops_dir)

    tasks = [
        AssetAcquisitionTask(
            url="https://example.com/assets/good.bin",
            asset_id="asset-good",
            expected_sha256=good_sha,
            download_path=good_file,
            hardware_steps=(
                {"action": "mouse_move", "params": {"x": 10, "y": 20}},
                {"action": "mouse_click", "params": {"x": 10, "y": 20}},
            ),
            capture_filename="good.png",
        ),
        AssetAcquisitionTask(
            url="https://example.com/assets/bad.bin",
            asset_id="asset-bad-sha",
            expected_sha256=wrong_sha,
            download_path=bad_file,
            hardware_steps=({"action": "mouse_click", "params": {"x": 5, "y": 5}},),
        ),
        AssetAcquisitionTask(
            url="https://example.com/assets/banned.bin",
            asset_id="asset-canon-violation",
            expected_sha256=good_sha,
            download_path=good_file,
            hardware_steps=(
                {
                    "action": "mouse_click",
                    "mechanism": "Runtime.evaluate",
                    "params": {"expr": "document.querySelector('a').click()"},
                },
            ),
        ),
    ]

    results = asyncio.run(
        executor.acquire_parallel_assets(
            tasks,
            broker=broker,
            hardware_dispatcher=_hw_dispatcher,
        )
    )

    assert len(results) == 3
    by_id: dict[str, AssetAcquisitionResult] = {r.asset_id: r for r in results}

    good_res = by_id["asset-good"]
    assert good_res.ok is True
    assert good_res.sha256_verified is True
    assert good_res.hardware_actions_executed == 2
    assert good_res.actual_sha256 == good_sha

    bad_sha_res = by_id["asset-bad-sha"]
    assert bad_sha_res.ok is False
    assert bad_sha_res.sha256_verified is False

    canon_res = by_id["asset-canon-violation"]
    assert canon_res.ok is False
    assert canon_res.error is not None
    assert "CanonLawViolationError" in canon_res.error

    assert broker.active_leases() == []
