"""Behavioral tests for ZT2 focus endurance E2E proof and CLI wiring."""

from __future__ import annotations

import argparse
import json
from typing import Any

import pytest

from fractalpus.commands.flywheel_crucible_cmd import (
    cmd_flywheel_crucible,
    register_parser,
)
from fractalpus.crucibles import focus_endurance_e2e_proof as mod
from fractalpus.crucibles.focus_endurance_e2e_proof import (
    SCHEMA,
    FocusEnduranceConfig,
    FocusEnduranceReceipt,
    run_focus_endurance_e2e_proof,
)
from fractalpus.desktop_pool.focus_isolation_telemetry import FocusIsolationTelemetry
from fractalpus.desktop_pool.human_yield_motion_verifier import (
    HumanYieldEvent,
    MotionSample,
)
from fractalpus.desktop_pool.multi_seat_lease_reaper import SeatLeaseRecord

EXPECTED_RECEIPT_KEYS = {
    "schema",
    "ok",
    "rounds_completed",
    "desktop1_focus_thefts",
    "max_yield_latency_ms",
    "rss_slope_mb_per_round",
    "handle_slope_per_round",
    "orphaned_leases",
    "orphaned_worktrees",
    "violations",
    "round_receipts",
    "evidence_kind",
}


def _make_clean_provider_kwargs(
    *,
    desktop_index: int = 2,
    yield_latency_ms: float = 4.0,
    source_driver: str = "win32_sendinput",
    remaining_active: int = 0,
    failed_leases: int = 0,
    orphaned_worktrees: int = 0,
    rss_values: list[float] | None = None,
    handle_values: list[int] | None = None,
) -> dict[str, Any]:
    rss_iter = iter(rss_values if rss_values is not None else [100.0, 100.5, 101.0, 101.5])
    handle_iter = iter(handle_values if handle_values is not None else [200, 201, 202, 203])
    base_now_ms = 1_700_000_000_000

    def focus_observer(
        round_index: int,
        seat_index: int,
        telemetry: FocusIsolationTelemetry,
        desktop_id: str,
        seat_id: str,
        registered_desktop_index: int,
        hdesk_uri: str,
        epoch: int,
        lease_token: str,
    ) -> None:
        obs_index = desktop_index if desktop_index != 2 else registered_desktop_index
        obs_uri = f"hdesk://desktop-{obs_index}"
        telemetry.record_observation(
            desktop_id=desktop_id,
            foreground_window=f"win-r{round_index}-s{seat_index}",
            foreground_desktop_index=obs_index,
            foreground_desktop_uri=obs_uri,
            epoch=epoch,
            lease_token=lease_token,
        )

    def yield_motion_provider(
        round_index: int,
        seat_index: int,
        seat_id: str,
    ) -> tuple[HumanYieldEvent, list[MotionSample]]:
        human_ts = 100.0 + (round_index * 100.0) + (seat_index * 10.0)
        event = HumanYieldEvent(
            human_input_ts_ms=human_ts,
            agent_yield_ts_ms=human_ts + yield_latency_ms,
            seat_id=seat_id,
            input_origin="hardware_os",
            source_driver=source_driver,
            yielded=True,
        )
        samples = [
            MotionSample(
                x=100.0,
                y=100.0,
                timestamp_ms=human_ts,
                input_origin="hardware_os",
                source_driver=source_driver,
            ),
            MotionSample(
                x=112.0,
                y=100.0,
                timestamp_ms=human_ts + 10.0,
                input_origin="hardware_os",
                source_driver=source_driver,
            ),
        ]
        return event, samples

    def lease_provider(round_index: int) -> list[SeatLeaseRecord]:
        leases: list[SeatLeaseRecord] = [
            SeatLeaseRecord(
                lease_id=f"lease-r{round_index}-released",
                holder_cid=f"cid-r{round_index}-released",
                pid=999999,
                expires_at_ms=base_now_ms - 1000,
                status="released",
                resource_kind="desktop",
                seat_id=f"r{round_index}-s0",
                pid_alive=False,
            )
        ]
        for idx in range(remaining_active):
            leases.append(
                SeatLeaseRecord(
                    lease_id=f"lease-r{round_index}-active-{idx}",
                    holder_cid=f"cid-r{round_index}-active-{idx}",
                    pid=999999,
                    expires_at_ms=base_now_ms + 60_000,
                    status="active",
                    resource_kind="desktop",
                    seat_id=f"r{round_index}-a{idx}",
                    pid_alive=True,
                )
            )
        for idx in range(failed_leases):
            leases.append(
                SeatLeaseRecord(
                    lease_id=f"lease-r{round_index}-failed-{idx}",
                    holder_cid=f"cid-r{round_index}-failed-{idx}",
                    pid=999999,
                    expires_at_ms=base_now_ms - 1000,
                    status="expired",
                    resource_kind="lock",
                    seat_id=f"r{round_index}-f{idx}",
                    lock_path=f"/nonexistent/outside/root/lock-{idx}.lock",
                    pid_alive=False,
                )
            )
        return leases

    def worktree_orphan_counter(round_index: int) -> int:
        return orphaned_worktrees

    def rss_sampler(round_index: int) -> float:
        return next(rss_iter, 101.5)

    def handle_sampler(round_index: int) -> int:
        return next(handle_iter, 203)

    return {
        "focus_observer": focus_observer,
        "yield_motion_provider": yield_motion_provider,
        "lease_provider": lease_provider,
        "worktree_orphan_counter": worktree_orphan_counter,
        "rss_sampler": rss_sampler,
        "handle_sampler": handle_sampler,
        "now_ms": base_now_ms,
    }


def _parse_cli_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_parser(subparsers)
    return parser.parse_args(argv)


def test_green_multi_round_endurance_proof() -> None:
    cfg = FocusEnduranceConfig(rounds=3, seats_per_round=2, max_yield_ms=16.0)
    receipt = run_focus_endurance_e2e_proof(cfg, **_make_clean_provider_kwargs())
    assert isinstance(receipt, FocusEnduranceReceipt)

    payload = receipt.to_dict()
    assert EXPECTED_RECEIPT_KEYS <= set(payload.keys())
    assert payload["schema"] == SCHEMA == "FocusEnduranceE2EProofV1"
    assert payload["ok"] is True
    assert payload["rounds_completed"] == 3
    assert payload["desktop1_focus_thefts"] == 0
    assert payload["orphaned_leases"] == 0
    assert payload["orphaned_worktrees"] == 0
    assert payload["violations"] == []
    assert len(payload["round_receipts"]) == 3
    assert payload["evidence_kind"] == "deterministic_e2e_proof"

    roundtrip = json.loads(json.dumps(payload))
    assert roundtrip == payload


def test_fail_closed_on_desktop1_focus_theft() -> None:
    cfg = FocusEnduranceConfig(rounds=2, seats_per_round=1)
    receipt = run_focus_endurance_e2e_proof(
        cfg,
        **_make_clean_provider_kwargs(desktop_index=1),
    )
    payload = receipt.to_dict()
    assert payload["ok"] is False
    assert payload["desktop1_focus_thefts"] >= 1
    assert any("focus" in str(v).lower() or "desktop" in str(v).lower() for v in payload["violations"])


def test_fail_closed_on_yield_latency_at_or_above_budget() -> None:
    cfg = FocusEnduranceConfig(rounds=2, seats_per_round=1, max_yield_ms=16.0)
    receipt = run_focus_endurance_e2e_proof(
        cfg,
        **_make_clean_provider_kwargs(yield_latency_ms=16.0),
    )
    payload = receipt.to_dict()
    assert payload["ok"] is False
    assert payload["max_yield_latency_ms"] >= 16.0
    assert any("yield" in str(v).lower() or "latency" in str(v).lower() for v in payload["violations"])


def test_fail_closed_on_banned_bypass_driver() -> None:
    cfg = FocusEnduranceConfig(rounds=2, seats_per_round=1)
    receipt = run_focus_endurance_e2e_proof(
        cfg,
        **_make_clean_provider_kwargs(source_driver="bpy"),
    )
    payload = receipt.to_dict()
    assert payload["ok"] is False
    assert any("bpy" in str(v).lower() or "driver" in str(v).lower() or "bypass" in str(v).lower() for v in payload["violations"])


def test_fail_closed_on_unbounded_rss_slope() -> None:
    cfg = FocusEnduranceConfig(rounds=3, seats_per_round=1, max_rss_slope_mb_per_round=5.0)
    receipt = run_focus_endurance_e2e_proof(
        cfg,
        **_make_clean_provider_kwargs(rss_values=[100.0, 120.0, 140.0, 160.0]),
    )
    payload = receipt.to_dict()
    assert payload["ok"] is False
    assert payload["rss_slope_mb_per_round"] > 5.0
    assert any("rss" in str(v).lower() for v in payload["violations"])


def test_fail_closed_on_unbounded_handle_slope() -> None:
    cfg = FocusEnduranceConfig(rounds=3, seats_per_round=1, max_handle_slope_per_round=10.0)
    receipt = run_focus_endurance_e2e_proof(
        cfg,
        **_make_clean_provider_kwargs(handle_values=[200, 230, 260, 290]),
    )
    payload = receipt.to_dict()
    assert payload["ok"] is False
    assert payload["handle_slope_per_round"] > 10.0
    assert any("handle" in str(v).lower() for v in payload["violations"])


def test_fail_closed_on_orphaned_lease() -> None:
    cfg = FocusEnduranceConfig(rounds=2, seats_per_round=1)
    receipt = run_focus_endurance_e2e_proof(
        cfg,
        **_make_clean_provider_kwargs(remaining_active=1, failed_leases=1),
    )
    payload = receipt.to_dict()
    assert payload["ok"] is False
    assert payload["orphaned_leases"] >= 1
    assert any("lease" in str(v).lower() for v in payload["violations"])


def test_fail_closed_on_orphaned_worktree() -> None:
    cfg = FocusEnduranceConfig(rounds=2, seats_per_round=1)
    receipt = run_focus_endurance_e2e_proof(
        cfg,
        **_make_clean_provider_kwargs(orphaned_worktrees=2),
    )
    payload = receipt.to_dict()
    assert payload["ok"] is False
    assert payload["orphaned_worktrees"] == 4
    assert any("worktree" in str(v).lower() for v in payload["violations"])


def test_cli_focus_endurance_wiring_success(capsys: pytest.CaptureFixture[str]) -> None:
    args = _parse_cli_args(
        [
            "flywheel-crucible",
            "--focus-endurance",
            "--rounds",
            "2",
            "--seats-per-round",
            "1",
            "--max-yield-ms",
            "16.0",
            "--json",
        ]
    )
    exit_code = cmd_flywheel_crucible(args)
    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload["schema"] == SCHEMA == "FocusEnduranceE2EProofV1"
    assert payload["ok"] is True
    assert payload["rounds_completed"] == 2


def test_cli_focus_endurance_wiring_failure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    failing_receipt = FocusEnduranceReceipt(
        schema=SCHEMA,
        ok=False,
        rounds_completed=1,
        desktop1_focus_thefts=1,
        max_yield_latency_ms=20.0,
        rss_slope_mb_per_round=0.0,
        handle_slope_per_round=0.0,
        orphaned_leases=0,
        orphaned_worktrees=0,
        violations=("desktop1_focus_theft",),
        round_receipts=(),
        evidence_kind="deterministic_e2e_proof",
    )

    def _fake_runner(*args: Any, **kwargs: Any) -> FocusEnduranceReceipt:
        return failing_receipt

    monkeypatch.setattr(mod, "run_focus_endurance_e2e_proof", _fake_runner)

    args = argparse.Namespace(
        focus_endurance=True,
        rounds=2,
        seats_per_round=1,
        max_yield_ms=16.0,
        json_out=True,
        keep_temp=False,
        depot_dir=None,
        max_rss_mb=50.0,
    )
    exit_code = cmd_flywheel_crucible(args)
    captured = capsys.readouterr()
    assert exit_code == 1
    payload = json.loads(captured.out)
    assert payload["schema"] == SCHEMA
    assert payload["ok"] is False
