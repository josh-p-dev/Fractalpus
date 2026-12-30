"""Comprehensive real-behavior tests for LiveFleetScheduler and gh-fleet-sched CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus import cli
from fractalpus.commands import discover_commands
from fractalpus.ghost_hands.live_fleet_scheduler import (
    SEAT_KINDS,
    VERIFICATION_LIVE,
    VERIFICATION_UNIT,
    CanonLawViolationError,
    FocusContentionError,
    HeadroomExhaustedError,
    HostHeadroom,
    LeaseCollisionError,
    LiveFleetScheduler,
    MutationContract,
    SeatRequest,
)


def _high_headroom(*, sampled_live: bool = False) -> HostHeadroom:
    return HostHeadroom(
        available_ram_mb=256 * 1024.0,
        available_cpu_cores=128.0,
        available_gpu_vram_mb=48 * 1024.0,
        total_ram_mb=256 * 1024.0,
        total_cpu_cores=128.0,
        sampled_live=sampled_live,
    )


def _make_request(
    idx: int,
    seat_kind: str,
    tmp_path: Path,
    *,
    seat_id: str | None = None,
    desktop_handle: str | None = None,
    hdesk_name: str | None = None,
    container_id: str | None = None,
    profile_dir: str | None = None,
    hwnd_leases: tuple[int, ...] | None = None,
    mutation_contract: MutationContract | None = None,
) -> SeatRequest:
    sid = seat_id or f"seat-{seat_kind}-{idx}"
    return SeatRequest(
        seat_id=sid,
        seat_kind=seat_kind,
        session_id=f"sess-{idx}",
        desktop_handle=desktop_handle if desktop_handle is not None else f"hdesk-handle-{idx}",
        hdesk_name=hdesk_name if hdesk_name is not None else f"FractalpusDesk_{idx}",
        container_id=container_id if container_id is not None else f"ctr-{idx:04d}",
        profile_dir=profile_dir if profile_dir is not None else str(tmp_path / f"profile-{idx}"),
        hwnd_leases=hwnd_leases if hwnd_leases is not None else (10000 + idx,),
        mutation_contract=mutation_contract or MutationContract(),
    )


def test_multi_hundred_seat_heterogeneous_scheduling(tmp_path: Path) -> None:
    """Admit 240+ concurrent seats across all three seat kinds with high headroom."""
    state_file = tmp_path / "fleet_state.json"
    headroom = _high_headroom()
    sched = LiveFleetScheduler(state_file=state_file, headroom_provider=lambda: headroom)

    total_seats = 240
    admitted_ids: set[str] = set()
    for i in range(total_seats):
        kind = SEAT_KINDS[i % len(SEAT_KINDS)]
        req = _make_request(i, kind, tmp_path)
        res = sched.admit(req, headroom=headroom)
        assert res["ok"] is True
        admitted_ids.add(req.seat_id)

    assert len(admitted_ids) == total_seats
    status = sched.status(headroom=headroom)
    assert status["active_count"] == total_seats
    assert status["active_seats"] == total_seats and len(status["seats"]) == total_seats
    by_kind = status["by_kind"]
    assert by_kind["docker_gui"] == 80
    assert by_kind["win_hdesk"] == 80
    assert by_kind["chrome_profile"] == 80


def test_disjoint_lease_collision_rejection(tmp_path: Path) -> None:
    """Overlapping seat_id, desktop_handle, hdesk_name, container_id, profile_dir, hwnd all raise LeaseCollisionError."""
    headroom = _high_headroom()
    sched = LiveFleetScheduler(state_file=tmp_path / "collisions.json", headroom_provider=lambda: headroom)

    base = _make_request(1, "win_hdesk", tmp_path)
    sched.admit(base, headroom=headroom)

    # 1. Overlapping seat_id
    with pytest.raises(LeaseCollisionError) as exc_sid:
        sched.admit(_make_request(2, "win_hdesk", tmp_path, seat_id=base.seat_id), headroom=headroom)
    assert base.seat_id in str(exc_sid.value)
    assert exc_sid.value.existing_seat_id == base.seat_id

    # 2. Overlapping desktop_handle
    with pytest.raises(LeaseCollisionError) as exc_dh:
        sched.admit(_make_request(3, "win_hdesk", tmp_path, desktop_handle=base.desktop_handle), headroom=headroom)
    assert exc_dh.value.existing_seat_id == base.seat_id

    # 3. Overlapping hdesk_name
    with pytest.raises(LeaseCollisionError) as exc_hn:
        sched.admit(_make_request(4, "win_hdesk", tmp_path, hdesk_name=base.hdesk_name), headroom=headroom)
    assert exc_hn.value.existing_seat_id == base.seat_id

    # 4. Overlapping container_id
    with pytest.raises(LeaseCollisionError) as exc_cid:
        sched.admit(_make_request(5, "docker_gui", tmp_path, container_id=base.container_id), headroom=headroom)
    assert exc_cid.value.existing_seat_id == base.seat_id

    # 5. Overlapping profile_dir
    with pytest.raises(LeaseCollisionError) as exc_pd:
        sched.admit(_make_request(6, "chrome_profile", tmp_path, profile_dir=base.profile_dir), headroom=headroom)
    assert exc_pd.value.existing_seat_id == base.seat_id

    # 6. Overlapping hwnd in hwnd_leases
    with pytest.raises(LeaseCollisionError) as exc_hwnd:
        sched.admit(_make_request(7, "win_hdesk", tmp_path, hwnd_leases=(99999, base.hwnd_leases[0])), headroom=headroom)
    assert exc_hwnd.value.existing_seat_id == base.seat_id


@pytest.mark.parametrize("forbidden_desktop", ["Default", "default", "winsta0\\default", "WinSta0\\Default"])
def test_desktop_1_focus_contention_rejected(tmp_path: Path, forbidden_desktop: str) -> None:
    """Desktop-1 / Default / winsta0\\default must raise FocusContentionError (subclass of LeaseCollisionError)."""
    headroom = _high_headroom()
    sched = LiveFleetScheduler(state_file=tmp_path / "focus.json", headroom_provider=lambda: headroom)
    req = _make_request(1, "win_hdesk", tmp_path, hdesk_name=forbidden_desktop)
    with pytest.raises(FocusContentionError) as exc:
        sched.admit(req, headroom=headroom)
    assert isinstance(exc.value, LeaseCollisionError)


def test_crash_safe_atomic_persistence_and_reload(tmp_path: Path) -> None:
    """Active leases and collision indices survive fresh reload; release() frees them and persists."""
    state_file = tmp_path / "fleet_state.json"
    headroom = _high_headroom()
    sched1 = LiveFleetScheduler(state_file=state_file, headroom_provider=lambda: headroom)

    r1 = _make_request(10, "docker_gui", tmp_path)
    r2 = _make_request(11, "win_hdesk", tmp_path)
    r3 = _make_request(12, "chrome_profile", tmp_path)
    for req in (r1, r2, r3):
        sched1.admit(req, headroom=headroom)

    assert state_file.exists()

    # Reload in a brand-new scheduler instance
    sched2 = LiveFleetScheduler(state_file=state_file, headroom_provider=lambda: headroom)
    status = sched2.status(headroom=headroom)
    assert status["active_count"] == 3

    # All collision indices must still reject duplicates
    with pytest.raises(LeaseCollisionError):
        sched2.admit(_make_request(20, "win_hdesk", tmp_path, hdesk_name=r2.hdesk_name), headroom=headroom)
    with pytest.raises(LeaseCollisionError):
        sched2.admit(_make_request(21, "docker_gui", tmp_path, container_id=r1.container_id), headroom=headroom)
    with pytest.raises(LeaseCollisionError):
        sched2.admit(_make_request(22, "chrome_profile", tmp_path, profile_dir=r3.profile_dir), headroom=headroom)
    with pytest.raises(LeaseCollisionError):
        sched2.admit(_make_request(23, "win_hdesk", tmp_path, hwnd_leases=r2.hwnd_leases), headroom=headroom)

    # Release r2 and verify it persists across reload
    rel = sched2.release(r2.seat_id)
    assert rel["ok"] is True

    sched3 = LiveFleetScheduler(state_file=state_file, headroom_provider=lambda: headroom)
    assert sched3.status(headroom=headroom)["active_count"] == 2
    # Freed hdesk_name and hwnd can now be re-leased
    re_admit = _make_request(24, "win_hdesk", tmp_path, hdesk_name=r2.hdesk_name, hwnd_leases=r2.hwnd_leases)
    assert sched3.admit(re_admit, headroom=headroom)["ok"] is True


@pytest.mark.parametrize(
    "contract",
    [
        MutationContract(command_argv=("blender", "scene.blend", "--python", "bpy.py")),
        MutationContract(command_argv=("blender", "--background", "scene.blend")),
        MutationContract(command_argv=("fluidsynth", "-ni", "sf2.sf2", "song.mid")),
        MutationContract(command_argv=("reaper", "-renderproject", "mix.rpp")),
        MutationContract(driver_flags=("Runtime.evaluate",)),
        MutationContract(driver_flags=("WM_SETTEXT",)),
        MutationContract(command_argv=("python", "-c", "import urllib.request")),
        MutationContract(command_argv=("curl", "http://example.invalid/api")),
        MutationContract(driver_flags=("osc://127.0.0.1:9000",)),
        MutationContract(driver_flags=("xmlrpc",)),
        MutationContract(driver_flags=("jsonrpc",)),
        MutationContract(driver_flags=("rpc_bypass",)),
    ],
)
def test_canon_law_1_rejects_banned_hollowing_shortcuts(tmp_path: Path, contract: MutationContract) -> None:
    """Every banned hollowing shortcut must raise CanonLawViolationError."""
    headroom = _high_headroom()
    sched = LiveFleetScheduler(state_file=tmp_path / "canon.json", headroom_provider=lambda: headroom)
    req = _make_request(1, "chrome_profile", tmp_path, mutation_contract=contract)
    with pytest.raises(CanonLawViolationError):
        sched.admit(req, headroom=headroom)


def test_dynamic_headroom_scaling_exhaustion_and_throttling(tmp_path: Path) -> None:
    """Capacity scales smoothly past 200+ seats; tight headroom raises HeadroomExhaustedError; 429/retry throttles."""
    sched = LiveFleetScheduler(state_file=tmp_path / "scale.json", headroom_provider=_high_headroom)

    high_plan = sched.plan(seat_kind="chrome_profile", requested_seats=250, headroom=_high_headroom())
    assert high_plan["admissible_additional"] >= 250
    assert high_plan["throttled"] is False

    # Tight headroom rejects admit
    tight = HostHeadroom(available_ram_mb=32.0, available_cpu_cores=0.05, available_gpu_vram_mb=0.0)
    with pytest.raises(HeadroomExhaustedError):
        sched.admit(_make_request(1, "chrome_profile", tmp_path), headroom=tight)

    # retry_after_seconds > 0 throttles to 0 additional seats
    throttled_retry = sched.compute_admissible_capacity(
        seat_kind="chrome_profile",
        headroom=_high_headroom(),
        retry_after_seconds=5.0,
    )
    assert throttled_retry["throttled"] is True
    assert throttled_retry["admissible_additional"] == 0

    # api_429_count > 0 smoothly reduces admissible capacity
    base_cap = sched.compute_admissible_capacity(
        seat_kind="chrome_profile",
        headroom=_high_headroom(),
        api_429_count=0,
    )["admissible_additional"]
    backed_off_cap = sched.compute_admissible_capacity(
        seat_kind="chrome_profile",
        headroom=_high_headroom(),
        api_429_count=2,
    )["admissible_additional"]
    assert 0 < backed_off_cap < base_cap


def test_honesty_ladder_verification_tier(tmp_path: Path) -> None:
    """verification_tier distinguishes unit_verified vs live_verified honestly."""
    synth = LiveFleetScheduler(
        state_file=tmp_path / "unit.json",
        headroom_provider=lambda: _high_headroom(sampled_live=False),
        live_backend_probed=False,
    )
    assert synth.verification_tier == VERIFICATION_UNIT

    live = LiveFleetScheduler(
        state_file=tmp_path / "live.json",
        headroom_provider=lambda: _high_headroom(sampled_live=True),
        live_backend_probed=True,
    )
    assert live.verification_tier == VERIFICATION_LIVE


def test_cli_organ_wiring_gate_gh_fleet_sched(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """ORGAN_WIRING_GATE: gh-fleet-sched is discovered and works end-to-end via fractalpus.cli.main."""
    commands = discover_commands()
    assert "gh-fleet-sched" in commands

    state_file = str(tmp_path / "cli_fleet.json")

    # plan
    rc_plan = cli.main(["gh-fleet-sched", "plan", "--state-file", state_file, "--seat-kind", "chrome_profile", "--requested-seats", "2", "--json"])
    assert rc_plan == 0
    plan_data = json.loads(capsys.readouterr().out)
    assert "admissible_additional" in plan_data

    # admit
    rc_admit = cli.main(
        [
            "gh-fleet-sched",
            "admit",
            "--state-file",
            state_file,
            "--seat-id",
            "cli-seat-1",
            "--seat-kind",
            "chrome_profile",
            "--profile-dir",
            str(tmp_path / "cli-profile-1"),
            "--hwnd",
            "424242",
            "--json",
        ]
    )
    assert rc_admit == 0
    admit_data = json.loads(capsys.readouterr().out)
    assert admit_data["ok"] is True

    # status
    rc_status = cli.main(["gh-fleet-sched", "status", "--state-file", state_file, "--json"])
    assert rc_status == 0
    status_data = json.loads(capsys.readouterr().out)
    assert status_data["active_count"] == 1

    # release
    rc_release = cli.main(["gh-fleet-sched", "release", "--state-file", state_file, "--seat-id", "cli-seat-1", "--json"])
    assert rc_release == 0
    release_data = json.loads(capsys.readouterr().out)
    assert release_data["ok"] is True
