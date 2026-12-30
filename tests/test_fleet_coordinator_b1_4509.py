"""Regression tests for Astra Round-2 P1 findings B1-17 and B1-18 (#4509).

- B1-17: Inline rollback in ``run_wave`` must NOT report ``rolled_back=True`` /
  ``rollback_completed=True`` when lease fencing is lost during rollback
  (either via heartbeat renewal failure or post-rollback ``verify()`` failure),
  and subsequent state-driven ``rollback_wave`` must retry that lane.
- B1-18: Selective ``rollback_wave(failed_repos=['a'])`` must preserve unrelated
  unresolved failed repositories (e.g. ``'b'``) in persisted ``failed_repos``
  and preserve previously rolled-back repositories in ``rolled_back_repos``.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.fleet import FleetRepo, parse_manifest
from fractalpus.fleet import rollback_wave as fleet_rollback_wave
from fractalpus.fleet import run_wave as fleet_run_wave
from fractalpus.resource_lease import LeaseOwnershipError, ResourceLeaseManager

# ---------------------------------------------------------------------------
# B1-17: Inline rollback accepts lost fencing
# ---------------------------------------------------------------------------


def test_b1_17_inline_rollback_rejects_fencing_loss_on_heartbeat_renew(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When heartbeat renew raises LeaseOwnershipError during inline rollback,
    the lane must remain failed with rolled_back=False and rollback_completed=False,
    and subsequent state-driven rollback_wave must retry it.
    """
    lease_dir = tmp_path / "b1_17_hb_leases"
    state_path = tmp_path / "b1_17_hb_state.json"

    manifest = parse_manifest(
        {
            "name": "b1-17-hb",
            "repos": [
                {
                    "name": "svc",
                    "visibility": "public",
                    "required_leases": ["gpu"],
                    "lease_ttl_seconds": 30.0,
                }
            ],
        }
    )

    in_rollback = threading.Event()
    renew_failed = threading.Event()
    real_renew = ResourceLeaseManager.renew

    def _fail_renew_during_rollback(
        self: ResourceLeaseManager,
        resource: str,
        *,
        fencing_token: int,
        ttl_seconds: float,
        owner_cid: str | None = None,
    ) -> Any:
        if in_rollback.is_set():
            renew_failed.set()
            raise LeaseOwnershipError("simulated lease stolen during rollback")
        return real_renew(
            self,
            resource,
            fencing_token=fencing_token,
            ttl_seconds=ttl_seconds,
            owner_cid=owner_cid,
        )

    monkeypatch.setattr(ResourceLeaseManager, "renew", _fail_renew_during_rollback)

    def _failing_ci(repo: FleetRepo, tokens: dict[str, int]) -> dict[str, Any]:
        return {"ok": False, "outcome": "command_failed", "error": "ci boom"}

    def _rb_waits_for_hb_loss(repo: FleetRepo, tokens: dict[str, int], reason: str) -> dict[str, Any]:
        in_rollback.set()
        assert renew_failed.wait(timeout=5.0), "heartbeat renew never fired during rollback"
        # Give heartbeat thread a moment to set fencing_lost_event and record the error.
        time.sleep(0.05)
        return {"ok": True}

    receipt = fleet_run_wave(
        manifest,
        lease_dir=lease_dir,
        state_path=state_path,
        runner=_failing_ci,
        rollback_runner=_rb_waits_for_hb_loss,
        heartbeat_interval_seconds=0.02,
    )

    lane = receipt["repos"]["svc"]
    assert receipt["ok"] is False
    assert lane["status"] == "failed"
    assert lane["outcome"] == "fencing_lost"
    assert lane["rolled_back"] is False
    assert lane["rollback_completed"] is False
    assert lane["rollback"]["ok"] is False
    assert lane["rollback"]["outcome"] == "fencing_lost"
    assert "simulated lease stolen during rollback" in lane["rollback"]["error"]
    assert receipt["failed_repos"] == ["svc"]
    assert receipt["rolled_back_repos"] == []

    # Restore real renew so subsequent recovery can reacquire a fresh lease and succeed.
    monkeypatch.undo()

    retried: list[str] = []
    recovery = fleet_rollback_wave(
        manifest,
        state_path=state_path,
        lease_dir=lease_dir,
        rollback_runner=lambda repo, tokens, reason: (retried.append(repo.name) or {"ok": True}),
    )
    assert recovery["ok"] is True
    assert retried == ["svc"]
    assert recovery["rolled_back_repos"] == ["svc"]
    assert recovery["already_rolled_back_repos"] == []


def test_b1_17_inline_rollback_rejects_fencing_loss_on_post_rollback_verify(
    tmp_path: Path,
) -> None:
    """Even when the heartbeat interval hasn't fired, if a lease is stolen during
    inline rollback, the post-rollback verify() must reject the rollback.
    """
    lease_dir = tmp_path / "b1_17_verify_leases"
    state_path = tmp_path / "b1_17_verify_state.json"
    mgr = ResourceLeaseManager(lease_dir)

    manifest = parse_manifest(
        {
            "name": "b1-17-verify",
            "repos": [
                {
                    "name": "svc",
                    "visibility": "public",
                    "required_leases": ["gpu"],
                    "lease_ttl_seconds": 60.0,
                }
            ],
        }
    )

    def _steal_during_rb(repo: FleetRepo, tokens: dict[str, int], reason: str) -> dict[str, Any]:
        # Simulate another owner forcefully taking over the lease while rollback runs.
        assert mgr.release("gpu", force=True) is True
        mgr.acquire("gpu", ttl_seconds=60.0, owner_cid="intruder")
        return {"ok": True}

    receipt = fleet_run_wave(
        manifest,
        lease_dir=lease_dir,
        state_path=state_path,
        runner=lambda repo, tokens: {"ok": False, "outcome": "command_failed", "error": "ci fail"},
        rollback_runner=_steal_during_rb,
        # Very long heartbeat interval so only post-rollback verify() catches the theft.
        heartbeat_interval_seconds=60.0,
    )

    lane = receipt["repos"]["svc"]
    assert receipt["ok"] is False
    assert lane["status"] == "failed"
    assert lane["outcome"] == "fencing_lost"
    assert lane["rolled_back"] is False
    assert lane["rollback_completed"] is False
    assert lane["rollback"]["ok"] is False
    assert lane["rollback"]["outcome"] == "fencing_lost"
    assert lane["released_leases"] == {"gpu": False}
    assert receipt["failed_repos"] == ["svc"]
    assert receipt["rolled_back_repos"] == []


# ---------------------------------------------------------------------------
# B1-18: Selective rollback forgets unresolved repositories
# ---------------------------------------------------------------------------


def test_b1_18_selective_rollback_preserves_unrelated_failed_repos(tmp_path: Path) -> None:
    """Running rollback_wave(failed_repos=['a']) when both 'a' and 'b' are failed
    must keep 'b' in persisted failed_repos so a subsequent state-driven rollback
    compensates 'b' instead of returning success with zero work.
    """
    lease_dir = tmp_path / "b1_18_leases"
    state_path = tmp_path / "b1_18_state.json"

    manifest = parse_manifest(
        {
            "name": "b1-18-selective",
            "repos": [
                {"name": "a", "visibility": "public"},
                {"name": "b", "visibility": "public"},
                {"name": "c", "visibility": "public"},
            ],
        }
    )

    # Run wave where 'a' and 'b' both fail independently, and 'c' passes.
    run_receipt = fleet_run_wave(
        manifest,
        lease_dir=lease_dir,
        state_path=state_path,
        fail_fast=False,
        runner=lambda repo, tokens: repo.name == "c",
    )
    assert run_receipt["failed_repos"] == ["a", "b"]
    assert run_receipt["rolled_back_repos"] == []

    # 1. Selectively roll back only 'a'.
    calls_1: list[str] = []
    rb1 = fleet_rollback_wave(
        manifest,
        state_path=state_path,
        failed_repos=["a"],
        lease_dir=lease_dir,
        rollback_runner=lambda repo, tokens, reason: (calls_1.append(repo.name) or {"ok": True}),
    )
    assert rb1["ok"] is True
    assert calls_1 == ["a"]
    assert rb1["rolled_back_repos"] == ["a"]

    persisted_after_1 = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted_after_1["failed_repos"] == ["b"], (
        "Selective rollback of 'a' must preserve unresolved failed repo 'b'"
    )
    assert persisted_after_1["rolled_back_repos"] == ["a"]

    # 2. Next state-driven rollback MUST discover and compensate 'b'.
    calls_2: list[str] = []
    rb2 = fleet_rollback_wave(
        manifest,
        state_path=state_path,
        lease_dir=lease_dir,
        rollback_runner=lambda repo, tokens, reason: (calls_2.append(repo.name) or {"ok": True}),
    )
    assert rb2["ok"] is True
    assert calls_2 == ["b"]
    assert rb2["rolled_back_repos"] == ["b"]

    persisted_after_2 = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted_after_2["failed_repos"] == []
    assert persisted_after_2["rolled_back_repos"] == ["a", "b"]


def test_b1_18_failed_selective_rollback_retains_both_repos(tmp_path: Path) -> None:
    """When selective rollback of 'a' fails, both 'a' and untouched 'b' remain in
    persisted failed_repos.
    """
    lease_dir = tmp_path / "b1_18_fail_leases"
    state_path = tmp_path / "b1_18_fail_state.json"

    manifest = parse_manifest(
        {
            "name": "b1-18-selective-fail",
            "repos": [
                {"name": "a", "visibility": "public"},
                {"name": "b", "visibility": "public"},
            ],
        }
    )

    fleet_run_wave(
        manifest,
        lease_dir=lease_dir,
        state_path=state_path,
        fail_fast=False,
        runner=lambda repo, tokens: False,
    )

    rb = fleet_rollback_wave(
        manifest,
        state_path=state_path,
        failed_repos=["a"],
        lease_dir=lease_dir,
        rollback_runner=lambda repo, tokens, reason: {"ok": False, "error": "rb failed"},
    )
    assert rb["ok"] is False

    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["failed_repos"] == ["a", "b"]
    assert persisted["rolled_back_repos"] == []
