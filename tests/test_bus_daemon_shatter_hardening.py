"""Fail-closed hardening tests for fractalpus.bus.daemon and fractalpus.bus.shatter."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

from fractalpus.bus.daemon import (
    BusDaemon,
    _is_pid_alive,
    is_daemon_alive,
    send_daemon_request,
)
from fractalpus.bus.shatter import (
    _dispatch_error,
    _has_valid_publishable_lanes,
    arbitrate_lanes_disjoint_s0,
    plan_collision_free_worktree_handoff,
)


def _write_state(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class TestDaemonFailClosed:
    def test_is_pid_alive_rejects_bool_and_non_positive(self) -> None:
        assert _is_pid_alive(True) is False
        assert _is_pid_alive(False) is False
        assert _is_pid_alive(0) is False
        assert _is_pid_alive(-10) is False
        assert _is_pid_alive(os.getpid()) is True

    def test_is_daemon_alive_rejects_bool_pid_and_port(self, tmp_path: Path) -> None:
        state_bool_pid = _write_state(
            tmp_path / "bool_pid.json",
            {"pid": True, "port": 12345, "nonce": "abc"},
        )
        assert is_daemon_alive(state_path=state_bool_pid) is False
        assert not state_bool_pid.exists()

        state_bool_port = _write_state(
            tmp_path / "bool_port.json",
            {"pid": os.getpid(), "port": True, "nonce": "abc"},
        )
        assert is_daemon_alive(state_path=state_bool_port) is False
        assert not state_bool_port.exists()

    def test_send_daemon_request_rejects_missing_or_bool_pid_port_nonce(
        self, tmp_path: Path
    ) -> None:
        for name, bad_state, expected_err in (
            ("missing_pid.json", {"port": 12345, "nonce": "abc"}, "invalid_daemon_pid"),
            ("bool_pid.json", {"pid": True, "port": 12345, "nonce": "abc"}, "invalid_daemon_pid"),
            ("bool_port.json", {"pid": os.getpid(), "port": True, "nonce": "abc"}, "invalid_daemon_port"),
            ("missing_nonce.json", {"pid": os.getpid(), "port": 12345}, "missing_daemon_nonce"),
            ("empty_nonce.json", {"pid": os.getpid(), "port": 12345, "nonce": ""}, "missing_daemon_nonce"),
        ):
            state_path = _write_state(tmp_path / name, bad_state)
            resp = send_daemon_request("ping", state_path=state_path)
            assert resp["ok"] is False
            assert resp["error"] == expected_err

    def test_handle_request_rejects_non_dict_payload_and_bad_warm_pool_count(
        self, tmp_path: Path
    ) -> None:
        daemon = BusDaemon(
            repo_root=tmp_path,
            state_path=tmp_path / "daemon.json",
            pool_root=tmp_path / "pool",
            target_warm_size=1,
            shell_factory=lambda: "shell-id",
            dispatch_fn=lambda slot, title, prompt: {"ok": False, "error": "boom"},
        )
        try:
            resp, stop = daemon._handle_request(
                {"action": "ping", "nonce": daemon.nonce, "payload": ["not-a-dict"]}
            )
            assert resp == {"ok": False, "error": "invalid_payload"}
            assert stop is False

            for bad_count in (True, False, 0, -3, "2"):
                resp, stop = daemon._handle_request(
                    {"action": "warm_pool", "nonce": daemon.nonce, "payload": {"count": bad_count}}
                )
                assert resp == {"ok": False, "error": "invalid_count"}
                assert stop is False

            # Valid happy-path ping with None payload
            ping_resp, stop = daemon._handle_request(
                {"action": "ping", "nonce": daemon.nonce, "payload": None}
            )
            assert ping_resp["ok"] is True
            assert stop is False

            # fast_spawn propagates dispatch_fn ok=False
            daemon.pool.claim_warm_slot = lambda **kwargs: SimpleNamespace(  # type: ignore[method-assign]
                conversation_id="cid-1",
                worktree_path=str(tmp_path / "wt"),
                branch_name="feat/s1",
                worktree_pool_hit=True,
                session_shell_hit=True,
                pool_claim_ms=0.1,
            )
            spawn_resp, stop = daemon._handle_request(
                {
                    "action": "fast_spawn",
                    "nonce": daemon.nonce,
                    "payload": {"slot": "s1", "title": "t1", "prompt": "p1"},
                }
            )
            assert spawn_resp == {"ok": False, "error": "boom"}
            assert stop is False
        finally:
            daemon.stop()


class TestShatterFailClosed:
    def test_has_valid_publishable_lanes_rejects_bool_lane_count(self) -> None:
        report = {
            "lane_count": True,
            "bus_launch_manifest": {"conversations": [{"slot": "a"}]},
        }
        assert _has_valid_publishable_lanes(report) is False

        report_ok = {
            "lane_count": 1,
            "bus_launch_manifest": {"conversations": [{"slot": "a"}]},
        }
        assert _has_valid_publishable_lanes(report_ok) is True

    def test_dispatch_error_rejects_missing_manifest_and_empty_slot(self, tmp_path: Path) -> None:
        base_report = {
            "disjoint_verified": True,
            "overlap_count": 0,
            "stage2_cone_audit": {"safe_for_parallel_dispatch": True},
            "stage2_contention": {"ast_edge_count": 0},
        }
        assert _dispatch_error(tmp_path, base_report) == "Missing or invalid bus_launch_manifest"

        empty_slot_report = {
            **base_report,
            "bus_launch_manifest": {
                "conversations": [{"slot": "", "files": ["a.py"], "owned_globs": ["a.py"], "depends_on": []}]
            },
        }
        assert _dispatch_error(tmp_path, empty_slot_report) == "Lane missing non-empty slot identifier"

    def test_arbitrate_and_handoff_reject_overlapping_lanes_and_accept_disjoint(
        self, tmp_path: Path
    ) -> None:
        overlapping = [
            {"slot": "a", "files": ["pkg/mod.py"], "owned_globs": ["pkg/mod.py"]},
            {"slot": "b", "files": ["pkg/mod.py"], "owned_globs": ["pkg/mod.py"]},
        ]
        arb_bad = arbitrate_lanes_disjoint_s0(overlapping, repo_root=tmp_path, prefer_native=False)
        assert arb_bad["disjoint_verified"] is False
        assert arb_bad["overlap_count"] >= 1

        handoff_bad = plan_collision_free_worktree_handoff(
            tmp_path,
            lanes=overlapping,
            wave_id="w-test",
            worktree_root=tmp_path / "wt",
            dry_run=True,
            emit_ledger=False,
        )
        assert handoff_bad["ok"] is False
        assert handoff_bad["collision_free"] is False

        disjoint = [
            {"slot": "a", "files": ["pkg/a.py"], "owned_globs": ["pkg/a.py"]},
            {"slot": "b", "files": ["pkg/b.py"], "owned_globs": ["pkg/b.py"]},
        ]
        arb_ok = arbitrate_lanes_disjoint_s0(disjoint, repo_root=tmp_path, prefer_native=False)
        assert arb_ok["disjoint_verified"] is True
        assert arb_ok["overlap_count"] == 0

        handoff_ok = plan_collision_free_worktree_handoff(
            tmp_path,
            lanes=disjoint,
            wave_id="w-test",
            worktree_root=tmp_path / "wt",
            dry_run=True,
            emit_ledger=False,
        )
        assert handoff_ok["ok"] is True
        assert handoff_ok["collision_free"] is True
        assert len(handoff_ok["worktrees"]) == 2
