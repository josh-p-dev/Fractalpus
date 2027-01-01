"""Behavioral and adversarial falsification tests for FB-1 (#8901).

Covers split-brain heartbeat quorum evaluation, epoch/fencing-token guards,
clock-skew detection, malformed input fail-closed behavior, serialization
round-trips, and end-to-end ``MultiRepoAutopilotHub`` wiring.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.heartbeat_quorum_guard import (
    QuorumGuardDecision,
    SupervisorHeartbeat,
    evaluate_heartbeat_quorum,
)
from fractalpus.autopilot.multi_repo_hub import MultiRepoAutopilotHub, enroll_repo


def _utc_now() -> datetime:
    return datetime(2027, 1, 1, 18, 0, 0, tzinfo=timezone.utc)


def _hb(
    supervisor_id: str,
    *,
    epoch: int = 1,
    fencing_token: int = 10,
    observed_utc: datetime | str | None = None,
    is_primary: bool = False,
    role: str = "witness",
    ttl_seconds: float = 30.0,
    metadata: dict[str, Any] | None = None,
) -> SupervisorHeartbeat:
    ts = _utc_now() if observed_utc is None else observed_utc
    return SupervisorHeartbeat(
        supervisor_id=supervisor_id,
        epoch=epoch,
        fencing_token=fencing_token,
        observed_utc=ts,
        is_primary=is_primary,
        role=role,
        ttl_seconds=ttl_seconds,
        metadata={} if metadata is None else metadata,
    )


def _healthy_cluster(now: datetime) -> list[SupervisorHeartbeat]:
    return [
        _hb(
            "sup-primary",
            epoch=5,
            fencing_token=101,
            observed_utc=now - timedelta(seconds=2),
            is_primary=True,
            role="primary",
        ),
        _hb(
            "sup-witness-a",
            epoch=5,
            fencing_token=101,
            observed_utc=now - timedelta(seconds=3),
            is_primary=False,
            role="witness",
        ),
        _hb(
            "sup-witness-b",
            epoch=5,
            fencing_token=101,
            observed_utc=now - timedelta(seconds=4),
            is_primary=False,
            role="witness",
        ),
    ]


class TestHealthyQuorum:
    def test_single_primary_with_fresh_witness_quorum_is_granted(self) -> None:
        now = _utc_now()
        decision = evaluate_heartbeat_quorum(
            _healthy_cluster(now),
            now_utc=now,
            min_epoch=4,
            min_fencing_token=100,
            quorum_size=2,
            candidate_primary_id="sup-primary",
            expected_epoch=5,
        )

        assert isinstance(decision, QuorumGuardDecision)
        assert decision.granted is True
        assert decision.split_brain_detected is False
        assert decision.quorum_reached is True
        assert decision.winning_primary_id == "sup-primary"
        assert decision.active_epoch == 5
        assert decision.fencing_token == 101
        assert decision.active_witness_count == 3
        assert decision.stale_witness_count == 0
        assert decision.required_quorum == 2
        assert decision.competing_primaries == ()
        assert isinstance(decision.receipt, dict)
        assert decision.receipt

        serialized = decision.to_dict()
        assert serialized["granted"] is True
        assert serialized["split_brain_detected"] is False
        assert serialized["quorum_reached"] is True
        assert serialized["winning_primary_id"] == "sup-primary"
        assert serialized["active_epoch"] == 5
        assert serialized["fencing_token"] == 101
        assert isinstance(serialized["receipt"], dict)


class TestSplitBrainDetection:
    def test_competing_primaries_at_equal_epoch_fail_closed(self) -> None:
        now = _utc_now()
        heartbeats = [
            _hb(
                "sup-alpha",
                epoch=7,
                fencing_token=20,
                observed_utc=now - timedelta(seconds=1),
                is_primary=True,
                role="primary",
            ),
            _hb(
                "sup-beta",
                epoch=7,
                fencing_token=21,
                observed_utc=now - timedelta(seconds=2),
                is_primary=True,
                role="primary",
            ),
            _hb(
                "sup-witness",
                epoch=7,
                fencing_token=20,
                observed_utc=now - timedelta(seconds=1),
                role="witness",
            ),
        ]

        decision = evaluate_heartbeat_quorum(heartbeats, now_utc=now)

        assert decision.granted is False
        assert decision.split_brain_detected is True
        assert "sup-alpha" in decision.competing_primaries
        assert "sup-beta" in decision.competing_primaries
        assert "equal" in decision.reason.lower()
        assert "epoch" in decision.reason.lower()

    def test_competing_primaries_with_stale_lower_epoch_fail_closed(self) -> None:
        now = _utc_now()
        heartbeats = [
            _hb(
                "sup-new",
                epoch=9,
                fencing_token=50,
                observed_utc=now - timedelta(seconds=1),
                is_primary=True,
                role="primary",
            ),
            _hb(
                "sup-old",
                epoch=6,
                fencing_token=30,
                observed_utc=now - timedelta(seconds=2),
                is_primary=True,
                role="primary",
            ),
            _hb(
                "sup-witness",
                epoch=9,
                fencing_token=50,
                observed_utc=now - timedelta(seconds=1),
                role="witness",
            ),
        ]

        decision = evaluate_heartbeat_quorum(heartbeats, now_utc=now)

        assert decision.granted is False
        assert decision.split_brain_detected is True
        assert "sup-new" in decision.competing_primaries
        assert "sup-old" in decision.competing_primaries

    def test_stale_primary_with_higher_epoch_than_fresh_primary_fails_closed(self) -> None:
        now = _utc_now()
        heartbeats = [
            _hb(
                "sup-fresh",
                epoch=4,
                fencing_token=10,
                observed_utc=now - timedelta(seconds=2),
                is_primary=True,
                role="primary",
            ),
            _hb(
                "sup-stale-higher",
                epoch=8,
                fencing_token=40,
                observed_utc=now - timedelta(seconds=120),
                is_primary=True,
                role="primary",
                ttl_seconds=30.0,
            ),
            _hb(
                "sup-witness-a",
                epoch=4,
                fencing_token=10,
                observed_utc=now - timedelta(seconds=2),
                role="witness",
            ),
            _hb(
                "sup-witness-b",
                epoch=4,
                fencing_token=10,
                observed_utc=now - timedelta(seconds=3),
                role="witness",
            ),
        ]

        decision = evaluate_heartbeat_quorum(heartbeats, now_utc=now)

        assert decision.granted is False
        assert decision.split_brain_detected is True


class TestQuorumAndPrimaryLiveness:
    def test_expired_witnesses_below_quorum_fail_closed(self) -> None:
        now = _utc_now()
        heartbeats = [
            _hb(
                "sup-primary",
                epoch=3,
                fencing_token=12,
                observed_utc=now - timedelta(seconds=1),
                is_primary=True,
                role="primary",
                ttl_seconds=30.0,
            ),
            _hb(
                "sup-witness-stale-1",
                epoch=3,
                fencing_token=12,
                observed_utc=now - timedelta(seconds=60),
                role="witness",
                ttl_seconds=30.0,
            ),
            _hb(
                "sup-witness-stale-2",
                epoch=3,
                fencing_token=12,
                observed_utc=now - timedelta(seconds=90),
                role="witness",
                ttl_seconds=30.0,
            ),
        ]

        decision = evaluate_heartbeat_quorum(heartbeats, now_utc=now, quorum_size=2)

        assert decision.granted is False
        assert decision.quorum_reached is False
        assert decision.active_witness_count == 1
        assert decision.stale_witness_count == 2

    def test_partial_witness_liveness_counts_accurately(self) -> None:
        now = _utc_now()
        heartbeats = [
            _hb(
                "sup-primary",
                epoch=3,
                fencing_token=12,
                observed_utc=now - timedelta(seconds=1),
                is_primary=True,
                role="primary",
            ),
            _hb(
                "sup-witness-fresh",
                epoch=3,
                fencing_token=12,
                observed_utc=now - timedelta(seconds=5),
                role="witness",
                ttl_seconds=30.0,
            ),
            _hb(
                "sup-witness-expired",
                epoch=3,
                fencing_token=12,
                observed_utc=now - timedelta(seconds=45),
                role="witness",
                ttl_seconds=30.0,
            ),
        ]

        decision = evaluate_heartbeat_quorum(heartbeats, now_utc=now, quorum_size=3)

        assert decision.granted is False
        assert decision.quorum_reached is False
        assert decision.active_witness_count == 2
        assert decision.stale_witness_count == 1

    def test_witnesses_only_without_fresh_primary_fails_closed(self) -> None:
        now = _utc_now()
        heartbeats = [
            _hb(
                "sup-witness-a",
                epoch=2,
                fencing_token=5,
                observed_utc=now - timedelta(seconds=1),
                role="witness",
            ),
            _hb(
                "sup-witness-b",
                epoch=2,
                fencing_token=5,
                observed_utc=now - timedelta(seconds=2),
                role="witness",
            ),
        ]

        decision = evaluate_heartbeat_quorum(heartbeats, now_utc=now)

        assert decision.granted is False
        assert decision.split_brain_detected is False

    def test_only_stale_primary_fails_closed_without_split_brain(self) -> None:
        now = _utc_now()
        heartbeats = [
            _hb(
                "sup-primary-old",
                epoch=2,
                fencing_token=5,
                observed_utc=now - timedelta(seconds=120),
                is_primary=True,
                role="primary",
                ttl_seconds=30.0,
            ),
            _hb(
                "sup-witness-a",
                epoch=2,
                fencing_token=5,
                observed_utc=now - timedelta(seconds=1),
                role="witness",
            ),
        ]

        decision = evaluate_heartbeat_quorum(heartbeats, now_utc=now)

        assert decision.granted is False
        assert decision.split_brain_detected is False


class TestMonotonicEpochFencing:
    def test_epoch_below_min_epoch_fails_closed(self) -> None:
        now = _utc_now()
        decision = evaluate_heartbeat_quorum(
            _healthy_cluster(now),
            now_utc=now,
            min_epoch=6,
        )
        assert decision.granted is False

    def test_expected_epoch_mismatch_fails_closed(self) -> None:
        now = _utc_now()
        decision = evaluate_heartbeat_quorum(
            _healthy_cluster(now),
            now_utc=now,
            expected_epoch=9,
        )
        assert decision.granted is False

    def test_fencing_token_below_min_fails_closed(self) -> None:
        now = _utc_now()
        decision = evaluate_heartbeat_quorum(
            _healthy_cluster(now),
            now_utc=now,
            min_fencing_token=200,
        )
        assert decision.granted is False

    def test_candidate_primary_id_mismatch_fails_closed(self) -> None:
        now = _utc_now()
        decision = evaluate_heartbeat_quorum(
            _healthy_cluster(now),
            now_utc=now,
            candidate_primary_id="sup-impostor",
        )
        assert decision.granted is False


class TestClockSkew:
    def test_future_timestamp_beyond_max_skew_fails_closed_with_receipt(self) -> None:
        now = _utc_now()
        heartbeats = [
            _hb(
                "sup-primary",
                epoch=5,
                fencing_token=101,
                observed_utc=now,
                is_primary=True,
                role="primary",
            ),
            _hb(
                "sup-skewed",
                epoch=5,
                fencing_token=101,
                observed_utc=now + timedelta(seconds=30),
                role="witness",
            ),
            _hb(
                "sup-witness-b",
                epoch=5,
                fencing_token=101,
                observed_utc=now,
                role="witness",
            ),
        ]

        decision = evaluate_heartbeat_quorum(
            heartbeats,
            now_utc=now,
            max_clock_skew_seconds=5.0,
        )

        assert decision.granted is False
        assert "clock_skew" in decision.reason.lower()
        assert "sup-skewed" in decision.receipt["clock_skewed_ids"]


class TestMalformedInputsFailClosed:
    def test_empty_heartbeats(self) -> None:
        decision = evaluate_heartbeat_quorum([], now_utc=_utc_now())
        assert decision.granted is False
        assert decision.split_brain_detected is False

    @pytest.mark.parametrize(
        "bad_hb",
        [
            {
                "supervisor_id": "sup-bool-epoch",
                "epoch": True,
                "fencing_token": 1,
                "observed_utc": _utc_now().isoformat(),
                "is_primary": True,
                "role": "primary",
                "ttl_seconds": 30.0,
            },
            {
                "supervisor_id": "sup-bool-token",
                "epoch": 1,
                "fencing_token": False,
                "observed_utc": _utc_now().isoformat(),
                "is_primary": True,
                "role": "primary",
                "ttl_seconds": 30.0,
            },
            {
                "supervisor_id": "sup-neg-epoch",
                "epoch": -1,
                "fencing_token": 1,
                "observed_utc": _utc_now().isoformat(),
                "is_primary": True,
                "role": "primary",
                "ttl_seconds": 30.0,
            },
            {
                "supervisor_id": "sup-zero-ttl",
                "epoch": 1,
                "fencing_token": 1,
                "observed_utc": _utc_now().isoformat(),
                "is_primary": True,
                "role": "primary",
                "ttl_seconds": 0.0,
            },
            {
                "supervisor_id": "sup-nan-ttl",
                "epoch": 1,
                "fencing_token": 1,
                "observed_utc": _utc_now().isoformat(),
                "is_primary": True,
                "role": "primary",
                "ttl_seconds": float("nan"),
            },
            {
                "supervisor_id": "sup-inf-ttl",
                "epoch": 1,
                "fencing_token": 1,
                "observed_utc": _utc_now().isoformat(),
                "is_primary": True,
                "role": "primary",
                "ttl_seconds": float("inf"),
            },
            {
                "supervisor_id": "sup-naive-ts",
                "epoch": 1,
                "fencing_token": 1,
                "observed_utc": "2027-01-01T18:00:00",
                "is_primary": True,
                "role": "primary",
                "ttl_seconds": 30.0,
            },
            {
                "supervisor_id": "",
                "epoch": 1,
                "fencing_token": 1,
                "observed_utc": _utc_now().isoformat(),
                "is_primary": True,
                "role": "primary",
                "ttl_seconds": 30.0,
            },
        ],
    )
    def test_malformed_heartbeat_entries_fail_closed(self, bad_hb: dict[str, Any]) -> None:
        now = _utc_now()
        decision = evaluate_heartbeat_quorum([bad_hb], now_utc=now)
        assert isinstance(decision, QuorumGuardDecision)
        assert decision.granted is False

    @pytest.mark.parametrize(
        "bad_now",
        [
            "not-a-timestamp",
            "2027-01-01T18:00:00",
            datetime(2027, 1, 1, 18, 0, 0),
        ],
    )
    def test_invalid_now_utc_fails_closed(self, bad_now: Any) -> None:
        now = _utc_now()
        decision = evaluate_heartbeat_quorum(_healthy_cluster(now), now_utc=bad_now)
        assert isinstance(decision, QuorumGuardDecision)
        assert decision.granted is False

    @pytest.mark.parametrize("bad_quorum_size", [0, -2, True, False])
    def test_invalid_quorum_size_fails_closed(self, bad_quorum_size: Any) -> None:
        now = _utc_now()
        decision = evaluate_heartbeat_quorum(
            _healthy_cluster(now),
            now_utc=now,
            quorum_size=bad_quorum_size,
        )
        assert isinstance(decision, QuorumGuardDecision)
        assert decision.granted is False


class TestMappingRoundTrip:
    def test_from_mapping_to_dict_round_trip(self) -> None:
        now = _utc_now()
        raw = {
            "supervisor_id": "sup-rt",
            "epoch": 4,
            "fencing_token": 77,
            "observed_utc": now.isoformat(),
            "is_primary": True,
            "role": "primary",
            "ttl_seconds": 45.0,
            "metadata": {"region": "us-east"},
        }
        parsed = SupervisorHeartbeat.from_mapping(raw, default_ttl_seconds=30.0)
        dumped = parsed.to_dict()
        reparsed = SupervisorHeartbeat.from_mapping(dumped, default_ttl_seconds=30.0)

        assert reparsed.supervisor_id == "sup-rt"
        assert reparsed.epoch == 4
        assert reparsed.fencing_token == 77
        assert reparsed.is_primary is True
        assert reparsed.role == "primary"
        assert reparsed.ttl_seconds == 45.0
        assert reparsed.metadata == {"region": "us-east"}

    def test_evaluate_accepts_raw_mapping_dicts(self) -> None:
        now = _utc_now()
        raw_heartbeats = [hb.to_dict() for hb in _healthy_cluster(now)]
        decision = evaluate_heartbeat_quorum(raw_heartbeats, now_utc=now)
        assert decision.granted is True
        assert decision.winning_primary_id == "sup-primary"


class TestMultiRepoAutopilotHubWiring:
    def test_default_single_hub_mode_ticks_and_records_granted_decision(
        self, tmp_path: Path
    ) -> None:
        repo_dir = tmp_path / "repo-default"
        repo_dir.mkdir()
        hub_dir = tmp_path / "hub-default"
        enroll_repo(repo_dir, interval=0.05, hub_dir=hub_dir)

        called: list[Path] = []

        def fake_tick(path: Path, _entry: Any) -> dict[str, Any]:
            called.append(path)
            return {"status": "running"}

        hub = MultiRepoAutopilotHub(
            hub_dir=hub_dir,
            tick_fn=fake_tick,
            use_adaptive_scheduler=False,
            enable_rsi_flywheel=False,
            enable_cross_repo_smartscript_sync=False,
        )

        receipts = hub.run_once()

        assert len(called) == 1
        assert len(receipts) == 1
        assert hub.last_quorum_decision is not None
        assert hub.last_quorum_decision.granted is True

    def test_competing_primaries_block_run_once_without_invoking_tick(
        self, tmp_path: Path
    ) -> None:
        repo_dir = tmp_path / "repo-split"
        repo_dir.mkdir()
        hub_dir = tmp_path / "hub-split"
        enroll_repo(repo_dir, interval=0.05, hub_dir=hub_dir)

        called: list[Path] = []

        def fake_tick(path: Path, _entry: Any) -> dict[str, Any]:
            called.append(path)
            return {"status": "running"}

        def split_brain_provider() -> list[SupervisorHeartbeat]:
            now = datetime.now(timezone.utc)
            return [
                _hb("sup-a", epoch=3, fencing_token=10, observed_utc=now, is_primary=True, role="primary"),
                _hb("sup-b", epoch=3, fencing_token=11, observed_utc=now, is_primary=True, role="primary"),
                _hb("sup-w", epoch=3, fencing_token=10, observed_utc=now, role="witness"),
            ]

        hub = MultiRepoAutopilotHub(
            hub_dir=hub_dir,
            tick_fn=fake_tick,
            use_adaptive_scheduler=False,
            enable_rsi_flywheel=False,
            enable_cross_repo_smartscript_sync=False,
            quorum_heartbeats_provider=split_brain_provider,
            enforce_heartbeat_quorum=True,
        )

        receipts = hub.run_once()

        assert called == []
        assert len(receipts) == 1
        assert receipts[0]["repo_dir"] is None
        assert receipts[0]["status"] == "quorum_blocked"
        assert receipts[0]["granted"] is False
        assert receipts[0]["split_brain_detected"] is True
        assert receipts[0]["quorum_decision"] is not None
        assert hub.last_quorum_decision is not None
        assert hub.last_quorum_decision.split_brain_detected is True

    def test_healthy_provider_executes_tick_normally(self, tmp_path: Path) -> None:
        repo_dir = tmp_path / "repo-healthy"
        repo_dir.mkdir()
        hub_dir = tmp_path / "hub-healthy"
        enroll_repo(repo_dir, interval=0.05, hub_dir=hub_dir)

        called: list[Path] = []

        def fake_tick(path: Path, _entry: Any) -> dict[str, Any]:
            called.append(path)
            return {"status": "running"}

        def healthy_provider() -> list[SupervisorHeartbeat]:
            now = datetime.now(timezone.utc)
            return _healthy_cluster(now)

        hub = MultiRepoAutopilotHub(
            hub_dir=hub_dir,
            tick_fn=fake_tick,
            use_adaptive_scheduler=False,
            enable_rsi_flywheel=False,
            enable_cross_repo_smartscript_sync=False,
            quorum_heartbeats_provider=healthy_provider,
            quorum_size=2,
            min_quorum_epoch=4,
            enforce_heartbeat_quorum=True,
        )

        receipts = hub.run_once()

        assert len(called) == 1
        assert len(receipts) == 1
        assert receipts[0]["status"] != "quorum_blocked"
        assert hub.last_quorum_decision is not None
        assert hub.last_quorum_decision.granted is True
        assert hub.last_quorum_decision.winning_primary_id == "sup-primary"

    def test_provider_exception_fails_closed_cleanly(self, tmp_path: Path) -> None:
        repo_dir = tmp_path / "repo-err"
        repo_dir.mkdir()
        hub_dir = tmp_path / "hub-err"
        enroll_repo(repo_dir, interval=0.05, hub_dir=hub_dir)

        called: list[Path] = []

        def fake_tick(path: Path, _entry: Any) -> dict[str, Any]:
            called.append(path)
            return {"status": "running"}

        def exploding_provider() -> list[SupervisorHeartbeat]:
            raise RuntimeError("witness transport unavailable")

        hub = MultiRepoAutopilotHub(
            hub_dir=hub_dir,
            tick_fn=fake_tick,
            use_adaptive_scheduler=False,
            enable_rsi_flywheel=False,
            enable_cross_repo_smartscript_sync=False,
            quorum_heartbeats_provider=exploding_provider,
            enforce_heartbeat_quorum=True,
        )

        receipts = hub.run_once()

        assert called == []
        assert len(receipts) == 1
        assert receipts[0]["repo_dir"] is None
        assert receipts[0]["status"] == "quorum_blocked"
        assert receipts[0]["granted"] is False
        assert hub.last_quorum_decision is not None
        assert hub.last_quorum_decision.granted is False
