"""Tests for XH-1 Isolated Chrome Profile & Tab-Group Lease Pool (#7394)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from fractalpus.desktop_pool.chrome_profile_pool import (
    CHROME_LOCK_FILES,
    HARDWARE_INPUT_POLICY,
    ChromeProfilePool,
    clean_chrome_lockfiles,
    validate_input_driver_policy,
)


@dataclass
class _FakeDecision:
    admitted: bool
    action: str = "admit"
    reason: str = "headroom_ok"
    retry_after_seconds: float = 0.0
    lease_id: str | None = None


class _FakeHeadroomBroker:
    def __init__(self, *, admit: bool = True, retry_after: float = 0.0, reason: str = "ok") -> None:
        self.admit = admit
        self.retry_after = retry_after
        self.reason = reason
        self.acquired: list[str] = []
        self.released: list[str] = []
        self._seq = 0

    def request_admission(
        self,
        *,
        workspace: str,
        provider: str | None = None,
        wait_age_seconds: float = 0.0,
        acquire_lease: bool = True,
    ) -> _FakeDecision:
        if not self.admit:
            return _FakeDecision(
                admitted=False,
                action="defer",
                reason=self.reason,
                retry_after_seconds=self.retry_after,
                lease_id=None,
            )
        self._seq += 1
        lid = f"hr-{self._seq}"
        if acquire_lease:
            self.acquired.append(lid)
        return _FakeDecision(
            admitted=True,
            action="admit",
            reason=self.reason,
            retry_after_seconds=0.0,
            lease_id=lid if acquire_lease else None,
        )

    def release_lease(self, lease_id: str) -> None:
        self.released.append(lease_id)


def test_parallel_isolated_profiles_and_cleanup(tmp_path: Path) -> None:
    broker = _FakeHeadroomBroker()
    pool = ChromeProfilePool(profile_root=tmp_path / "profiles", headroom_broker=broker)

    res_a = pool.acquire_profile("agent-alpha")
    res_b = pool.acquire_profile("agent-beta")

    assert res_a.ok and res_a.admitted and res_a.lease is not None
    assert res_b.ok and res_b.admitted and res_b.lease is not None
    assert res_a.lease.profile_dir != res_b.lease.profile_dir
    assert res_a.lease.input_policy == HARDWARE_INPUT_POLICY
    assert Path(res_a.lease.profile_dir).is_dir()
    assert Path(res_b.lease.profile_dir).is_dir()

    # Plant Chrome singleton lockfiles and verify cleanup on release.
    profile_a = Path(res_a.lease.profile_dir)
    for name in CHROME_LOCK_FILES:
        (profile_a / name).write_text("lock", encoding="utf-8")

    rel = pool.release_profile(res_a.lease.lease_id)
    assert rel["ok"] and rel["released"]
    assert set(rel["removed_lockfiles"]) == set(CHROME_LOCK_FILES)
    assert rel["removed_profile_dir"] is True
    assert not profile_a.exists()
    assert res_a.lease.headroom_lease_id in broker.released

    pool.teardown_all()
    assert pool.snapshot()["active_lease_count"] == 0


def test_headroom_backpressure_defers_without_static_cap(tmp_path: Path) -> None:
    broker = _FakeHeadroomBroker(
        admit=False,
        retry_after=12.5,
        reason="http_429_retry_after",
    )
    pool = ChromeProfilePool(profile_root=tmp_path / "profiles", headroom_broker=broker)

    res = pool.acquire_profile("agent-gamma", provider="example")
    assert res.ok is True
    assert res.admitted is False
    assert res.action == "defer"
    assert res.reason == "http_429_retry_after"
    assert res.retry_after_seconds == 12.5
    assert res.lease is None


def test_canon_law_1_rejects_bypass_drivers(tmp_path: Path) -> None:
    broker = _FakeHeadroomBroker()
    pool = ChromeProfilePool(profile_root=tmp_path / "profiles", headroom_broker=broker)

    for bad_driver in ("cdp", "Runtime.evaluate", "headless", "curl", "WM_SETTEXT"):
        allowed, reason = validate_input_driver_policy(bad_driver)
        assert allowed is False
        assert "canon_law_1_forbidden_driver" in reason

        res = pool.acquire_profile("agent-bad", input_driver=bad_driver)
        assert res.ok is False
        assert res.admitted is False
        assert "canon_law_1_forbidden_driver" in res.reason

    allowed_ok, _ = validate_input_driver_policy("ghost_hands_hardware")
    assert allowed_ok is True


def test_default_chrome_profile_and_traversal_forbidden(tmp_path: Path) -> None:
    broker = _FakeHeadroomBroker()
    pool = ChromeProfilePool(profile_root=tmp_path / "profiles", headroom_broker=broker)

    default_path = "Google" + "/Chrome" + "/User Data" + "/Default"
    res_default = pool.acquire_profile("agent-x", requested_profile_dir=default_path)
    assert res_default.ok is False
    assert res_default.reason == "default_chrome_profile_forbidden"

    res_traversal = pool.acquire_profile("agent-x", requested_profile_dir="../escape")
    assert res_traversal.ok is False
    assert res_traversal.reason == "default_chrome_profile_forbidden"


def test_crash_safe_tier_b_pause_and_resume(tmp_path: Path) -> None:
    broker = _FakeHeadroomBroker()
    root = tmp_path / "profiles"
    pool = ChromeProfilePool(profile_root=root, headroom_broker=broker)

    res = pool.acquire_profile("agent-checkout", cleanup_temp_dir=False)
    assert res.admitted and res.lease is not None
    lease = res.lease

    paused = pool.pause_for_tier_b(
        lease.lease_id,
        reason="payment_confirmation_required",
        category="payment",
        details={"amount_usd": 42},
    )
    assert paused["ok"] is True
    assert paused["status"] == "paused_tier_b"

    flag_path = Path(paused["pause_flag_path"])
    assert flag_path.is_file()
    raw = json.loads(flag_path.read_text(encoding="utf-8"))
    assert raw["category"] == "payment"
    assert raw["reason"] == "payment_confirmation_required"

    # Simulate restart / fresh pool instance reading persisted pause state.
    reloaded_pool = ChromeProfilePool(profile_root=root, headroom_broker=broker)
    loaded = reloaded_pool.load_tier_b_pause_state(lease.profile_dir)
    assert loaded is not None
    assert loaded.category == "payment"
    assert loaded.reason == "payment_confirmation_required"

    resumed = pool.resume_from_tier_b(lease.lease_id)
    assert resumed["ok"] is True
    assert resumed["status"] == "active"
    assert resumed["pause_flag_removed"] is True
    assert not flag_path.exists()


def test_tab_group_leases_and_stale_reap(tmp_path: Path) -> None:
    now_box = [1000.0]
    alive_pids = {111: True, 222: False}
    broker = _FakeHeadroomBroker()
    pool = ChromeProfilePool(
        profile_root=tmp_path / "profiles",
        headroom_broker=broker,
        clock=lambda: now_box[0],
        pid_alive_fn=lambda pid: alive_pids.get(pid, False),
    )

    res_live = pool.acquire_profile("live-agent", owner_pid=111, lease_ttl_seconds=60.0)
    res_dead = pool.acquire_profile("dead-agent", owner_pid=222, lease_ttl_seconds=60.0)
    assert res_live.lease is not None and res_dead.lease is not None

    grp = pool.acquire_tab_group(
        res_live.lease.lease_id,
        label="research",
        color="green",
        tab_ids=("tab-1", "tab-2"),
    )
    assert grp["ok"] is True
    group_id = grp["tab_group"]["group_id"]

    rel_grp = pool.release_tab_group(res_live.lease.lease_id, group_id)
    assert rel_grp["ok"] is True
    assert rel_grp["remaining_tab_groups"] == 0

    reap = pool.reap_stale_leases()
    assert reap["reaped_count"] == 1
    assert res_dead.lease.lease_id in reap["reaped_lease_ids"]
    assert reap["active_lease_count"] == 1

    # Advance past TTL to reap remaining lease.
    now_box[0] = 1061.0
    reap2 = pool.reap_stale_leases()
    assert reap2["reaped_count"] == 1
    assert reap2["active_lease_count"] == 0


def test_clean_chrome_lockfiles_missing_dir(tmp_path: Path) -> None:
    assert clean_chrome_lockfiles(tmp_path / "does-not-exist") == []


def test_desktop_pool_package_entrypoint_exposes_chrome_profile_pool(tmp_path: Path) -> None:
    """Verify the live fractalpus.desktop_pool package consumer exports and runs the pool."""
    from fractalpus import desktop_pool

    broker = _FakeHeadroomBroker()
    pool = desktop_pool.ChromeProfilePool(
        profile_root=tmp_path / "pkg_profiles",
        headroom_broker=broker,
    )
    res = pool.acquire_profile("pkg-agent", input_driver=desktop_pool.HARDWARE_INPUT_POLICY)
    assert res.ok is True and res.admitted is True and res.lease is not None
    allowed, _ = desktop_pool.validate_input_driver_policy("os_hardware")
    assert allowed is True
    denied, reason = desktop_pool.validate_input_driver_policy("cdp")
    assert denied is False and "canon_law_1_forbidden_driver" in reason
    pool.teardown_all()
    assert pool.snapshot()["active_lease_count"] == 0
