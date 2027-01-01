"""Behavioral and adversarial falsification tests for GD-2 lease failover verifier."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from typing import Any

import pytest

from fractalpus.bus_cells import directory_lease_verifier as dlv
from fractalpus.bus_cells import lease_failover_verifier as lfv


def _assert_utc_iso(ts: str) -> None:
    parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timedelta(0)


def _assert_sha384_hex(digest: str) -> None:
    expected_hex_len = hashlib.sha384().digest_size * 2
    assert isinstance(digest, str)
    assert len(digest) == expected_hex_len
    int(digest, 16)


class TestQuorumFailoverHappyPaths:
    """Deterministic L0/L1 crash failover with monotonic sequence & PQC digest."""

    @pytest.mark.parametrize(
        ("role_key", "prev_cid", "cand_cid", "prev_seq"),
        [
            ("l0/executive", "cid-l0-alpha", "cid-l0-beta", 1),
            ("l1/chief_of_staff", "cid-l1-alpha", "cid-l1-beta", 7),
        ],
    )
    def test_l0_and_l1_crash_failover_succeeds(
        self,
        role_key: str,
        prev_cid: str,
        cand_cid: str,
        prev_seq: int,
    ) -> None:
        result = lfv.verify_quorum_lease_failover(
            role_key=role_key,
            previous_leader_cid=prev_cid,
            previous_rotation_seq=prev_seq,
            candidate_leader_cid=cand_cid,
            voters=["v1", "v2", "v3"],
            simulated_crash_utc="2027-01-01T12:00:00Z",
        )
        assert result.ok is True
        assert result.error_code == lfv.LEASE_FAILOVER_OK
        assert result.role_key == role_key
        assert result.previous_leader_cid == prev_cid
        assert result.previous_rotation_seq == prev_seq
        assert result.new_leader_cid == cand_cid
        assert result.new_rotation_seq == prev_seq + 1
        assert result.quorum_votes == 3
        assert result.quorum_required == 2
        assert result.split_brain_windows == 0
        assert result.stale_write_blocked is True
        assert result.stale_write_result is not None
        assert result.stale_write_result.ok is False
        assert result.stale_write_result.error_code == lfv.STALE_LEADER_FENCED
        _assert_sha384_hex(result.digest_sha384)
        _assert_utc_iso(result.verified_at_utc)

        # Directory snapshot must pass static directory lease fencing verifier.
        dir_check = dlv.verify_bus_directory_entries(
            result.directory_entries,
            baseline_rotation_seq={role_key: prev_seq},
        )
        assert dir_check.ok is True
        assert dir_check.error_code == ""
        assert [
            (e["status"], e["lease_cid"], e["rotation_seq"])
            for e in result.directory_entries
        ] == [
            ("retired", prev_cid, prev_seq),
            ("active", cand_cid, prev_seq + 1),
        ]

    def test_exact_majority_quorum_with_typed_votes(self) -> None:
        votes = [
            lfv.FailoverNodeVote(
                voter_id="node-a",
                voted_for_cid="cid-next",
                signature_alg="ml-dsa-87",
                rotation_seq=5,
                voted_at_utc="2027-01-01T12:00:01Z",
                approved=True,
            ),
            lfv.QuorumVote(
                voter_id="node-b",
                voted_for_cid="cid-next",
                signature_alg="slh-dsa-sha2-256f",
                rotation_seq=5,
                voted_at_utc="2027-01-01T12:00:02Z",
                approved=True,
            ),
        ]
        result = lfv.verify_quorum_lease_failover(
            role_key="l1/ops",
            previous_leader_cid="cid-old",
            previous_rotation_seq=4,
            candidate_leader_cid="cid-next",
            voters=["node-a", "node-b", "node-c"],
            votes_for_candidate=votes,
            simulated_crash_utc="2027-01-01T12:00:00Z",
        )
        assert result.ok is True
        assert result.quorum_votes == 2
        assert result.quorum_required == 2
        assert result.new_rotation_seq == 5

    def test_digest_is_deterministic_canonical_sha384(self) -> None:
        d1 = lfv.compute_failover_digest({"b": 2, "a": 1})
        d2 = lfv.compute_failover_digest({"a": 1, "b": 2})
        assert d1 == d2
        _assert_sha384_hex(d1)

        with pytest.raises(TypeError):
            lfv.compute_failover_digest(["not", "a", "mapping"])  # type: ignore[arg-type]


class TestStaleLeaderFencing:
    """Zombie former leader writes fail closed; active leader write succeeds."""

    def test_stale_rotation_seq_blocked(self) -> None:
        res = lfv.verify_stale_leader_write(
            role_key="l0/exec",
            active_leader_cid="cid-new",
            active_rotation_seq=3,
            attempted_leader_cid="cid-old",
            attempted_rotation_seq=2,
        )
        assert res.ok is False
        assert res.error_code == lfv.STALE_LEADER_FENCED
        assert res.reason == "stale_rotation_seq"
        _assert_utc_iso(res.checked_at_utc)

    def test_same_rotation_seq_different_cid_blocked(self) -> None:
        res = lfv.verify_stale_leader_write(
            role_key="l0/exec",
            active_leader_cid="cid-new",
            active_rotation_seq=3,
            attempted_leader_cid="cid-imposter",
            attempted_rotation_seq=3,
        )
        assert res.ok is False
        assert res.error_code == lfv.STALE_LEADER_FENCED
        assert res.reason == "stale_leader_cid_mismatch"

    def test_future_rotation_seq_mismatch_blocked(self) -> None:
        res = lfv.verify_stale_leader_write(
            role_key="l0/exec",
            active_leader_cid="cid-new",
            active_rotation_seq=3,
            attempted_leader_cid="cid-new",
            attempted_rotation_seq=4,
        )
        assert res.ok is False
        assert res.error_code == lfv.STALE_LEADER_FENCED

    def test_active_leader_matching_cid_and_seq_succeeds(self) -> None:
        res = lfv.verify_stale_leader_write(
            role_key="l0/exec",
            active_leader_cid="cid-new",
            active_rotation_seq=3,
            attempted_leader_cid="cid-new",
            attempted_rotation_seq=3,
        )
        assert res.ok is True
        assert res.error_code == ""
        assert res.reason == "active_leader_authorized"

    @pytest.mark.parametrize("bad_seq", [-1, True, False, "3", None])
    def test_invalid_rotation_seq_fails_closed(self, bad_seq: Any) -> None:
        res = lfv.verify_stale_leader_write(
            role_key="l0/exec",
            active_leader_cid="cid-new",
            active_rotation_seq=3,
            attempted_leader_cid="cid-new",
            attempted_rotation_seq=bad_seq,
        )
        assert res.ok is False
        assert res.error_code == lfv.STALE_LEADER_FENCED


class TestQuorumFailureAndSpoofing:
    """Insufficient votes, empty pool, duplicate spoofing, and rogue voters fail closed."""

    def test_insufficient_votes_does_not_transfer_lease(self) -> None:
        res = lfv.verify_quorum_lease_failover(
            role_key="l1/ops",
            previous_leader_cid="cid-old",
            previous_rotation_seq=5,
            candidate_leader_cid="cid-new",
            voters=["v1", "v2", "v3"],
            votes_for_candidate=["v1"],
            simulated_crash_utc="2027-01-01T12:00:00Z",
        )
        assert res.ok is False
        assert res.error_code == lfv.QUORUM_UNAVAILABLE
        assert res.new_leader_cid == "cid-old"
        assert res.new_rotation_seq == 5
        assert res.quorum_votes == 1
        assert res.quorum_required == 2
        _assert_sha384_hex(res.digest_sha384)

    def test_empty_voter_pool_fails_closed(self) -> None:
        res = lfv.verify_quorum_lease_failover(
            role_key="l1/ops",
            previous_leader_cid="cid-old",
            previous_rotation_seq=2,
            candidate_leader_cid="cid-new",
            voters=[],
        )
        assert res.ok is False
        assert res.error_code == lfv.QUORUM_UNAVAILABLE
        assert res.new_leader_cid == "cid-old"
        assert res.new_rotation_seq == 2

    def test_duplicate_voter_spoofing_deduplicated_and_blocked(self) -> None:
        res = lfv.verify_quorum_lease_failover(
            role_key="l1/ops",
            previous_leader_cid="cid-old",
            previous_rotation_seq=2,
            candidate_leader_cid="cid-new",
            voters=["v1", "v2", "v3"],
            votes_for_candidate=["v1", "v1", "v1"],
        )
        assert res.ok is False
        assert res.error_code == lfv.QUORUM_UNAVAILABLE
        assert res.quorum_votes == 1
        assert any(v.get("reason") == "duplicate_voter_spoof" for v in res.violations)

    def test_non_member_rogue_voter_rejected(self) -> None:
        res = lfv.verify_quorum_lease_failover(
            role_key="l1/ops",
            previous_leader_cid="cid-old",
            previous_rotation_seq=2,
            candidate_leader_cid="cid-new",
            voters=["v1", "v2", "v3"],
            votes_for_candidate=["v1", "rogue-node", "mallory"],
        )
        assert res.ok is False
        assert res.error_code == lfv.QUORUM_UNAVAILABLE
        assert res.quorum_votes == 1
        assert any(v.get("reason") == "vote_from_non_member_voter" for v in res.violations)

    def test_zero_explicit_votes_fails_closed(self) -> None:
        res = lfv.verify_quorum_lease_failover(
            role_key="l1/ops",
            previous_leader_cid="cid-old",
            previous_rotation_seq=2,
            candidate_leader_cid="cid-new",
            voters=["v1", "v2", "v3"],
            votes_for_candidate=[],
        )
        assert res.ok is False
        assert res.error_code == lfv.QUORUM_UNAVAILABLE
        assert res.quorum_votes == 0


class TestSplitBrainDetection:
    """Injected dual-active entries must fail closed with SPLIT_BRAIN_DETECTED."""

    def test_injected_dual_active_entry_triggers_split_brain_detected(self) -> None:
        res = lfv.simulate_coordinator_crash_failover(
            role_key="l0/lead",
            previous_leader_cid="cid-old",
            previous_rotation_seq=1,
            candidate_leader_cid="cid-new",
            voters=["v1", "v2", "v3"],
            simulated_crash_utc="2027-01-01T12:00:00Z",
            injected_entries=[
                {
                    "role_key": "l0/lead",
                    "rotation_seq": 1,
                    "lease_cid": "cid-old",
                    "fenced_at_utc": "2027-01-01T12:00:02Z",
                    "status": "active",
                }
            ],
        )
        assert res.ok is False
        assert res.error_code == lfv.SPLIT_BRAIN_DETECTED
        assert res.split_brain_windows >= 1
        assert res.new_leader_cid == "cid-old"
        assert res.new_rotation_seq == 1
        _assert_sha384_hex(res.digest_sha384)


class TestPqcStrictEnforcement:
    """Legacy algorithms fail closed under pqc_strict=True."""

    @pytest.mark.parametrize("legacy_alg", ["ed25519", "rsa", "ecdsa"])
    def test_legacy_alg_rejected_in_failover_and_stale_write(self, legacy_alg: str) -> None:
        stale_res = lfv.verify_stale_leader_write(
            role_key="l0/exec",
            active_leader_cid="cid-a",
            active_rotation_seq=1,
            attempted_leader_cid="cid-a",
            attempted_rotation_seq=1,
            signature_alg=legacy_alg,
            pqc_strict=True,
        )
        assert stale_res.ok is False
        assert stale_res.error_code == lfv.PQC_LEGACY_ALG_REJECTED

        failover_res = lfv.verify_quorum_lease_failover(
            role_key="l0/exec",
            previous_leader_cid="cid-a",
            previous_rotation_seq=1,
            candidate_leader_cid="cid-b",
            voters=["v1", "v2", "v3"],
            signature_alg=legacy_alg,
            pqc_strict=True,
        )
        assert failover_res.ok is False
        assert failover_res.error_code == lfv.PQC_LEGACY_ALG_REJECTED

    def test_legacy_signed_individual_vote_excluded_from_quorum(self) -> None:
        votes = [
            lfv.FailoverNodeVote("v1", "cid-b", signature_alg="ml-dsa-65"),
            lfv.FailoverNodeVote("v2", "cid-b", signature_alg="ed25519"),
        ]
        res = lfv.verify_quorum_lease_failover(
            role_key="l0/exec",
            previous_leader_cid="cid-a",
            previous_rotation_seq=1,
            candidate_leader_cid="cid-b",
            voters=["v1", "v2", "v3"],
            votes_for_candidate=votes,
            pqc_strict=True,
        )
        assert res.ok is False
        assert res.error_code == lfv.QUORUM_UNAVAILABLE
        assert res.quorum_votes == 1
        assert any(v.get("code") == lfv.PQC_LEGACY_ALG_REJECTED for v in res.violations)

    def test_pqc_strict_false_permits_legacy_test_mode(self) -> None:
        res = lfv.verify_quorum_lease_failover(
            role_key="l0/exec",
            previous_leader_cid="cid-a",
            previous_rotation_seq=1,
            candidate_leader_cid="cid-b",
            voters=["v1", "v2", "v3"],
            signature_alg="ed25519",
            pqc_strict=False,
        )
        assert res.ok is True
        assert res.error_code == lfv.LEASE_FAILOVER_OK


class TestInputValidationAndChainedFailovers:
    """Strict input validation, multi-hop chains, and defensive copies."""

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"role_key": "   ", "previous_leader_cid": "a", "previous_rotation_seq": 1, "candidate_leader_cid": "b"},
            {"role_key": "l1/a", "previous_leader_cid": "", "previous_rotation_seq": 1, "candidate_leader_cid": "b"},
            {"role_key": "l1/a", "previous_leader_cid": "a", "previous_rotation_seq": 1, "candidate_leader_cid": "a"},
            {"role_key": "l1/a", "previous_leader_cid": "a", "previous_rotation_seq": True, "candidate_leader_cid": "b"},
            {"role_key": "l1/a", "previous_leader_cid": "a", "previous_rotation_seq": -1, "candidate_leader_cid": "b"},
            {
                "role_key": "l1/a",
                "previous_leader_cid": "a",
                "previous_rotation_seq": 1,
                "candidate_leader_cid": "b",
                "simulated_crash_utc": "2027-01-01T12:00:00",
            },
            {
                "role_key": "l1/a",
                "previous_leader_cid": "a",
                "previous_rotation_seq": 1,
                "candidate_leader_cid": "b",
                "simulated_crash_utc": "2027-01-01T12:00:00+02:00",
            },
        ],
    )
    def test_invalid_inputs_fail_closed(self, kwargs: dict[str, Any]) -> None:
        res = lfv.verify_quorum_lease_failover(voters=["v1", "v2", "v3"], **kwargs)
        assert res.ok is False
        assert res.error_code == lfv.STALE_LEADER_FENCED

    def test_chained_multi_hop_failovers_fence_all_prior_leaders(self) -> None:
        chain = ["cid-1", "cid-2", "cid-3", "cid-4"]
        seq = 1
        current = chain[0]
        historical: list[tuple[str, int]] = []

        for nxt in chain[1:]:
            res = lfv.verify_quorum_lease_failover(
                role_key="l0/exec",
                previous_leader_cid=current,
                previous_rotation_seq=seq,
                candidate_leader_cid=nxt,
                voters=["v1", "v2", "v3"],
            )
            assert res.ok is True
            assert res.new_rotation_seq == seq + 1
            historical.append((current, seq))
            current = nxt
            seq = res.new_rotation_seq

        assert seq == 4
        for old_cid, old_seq in historical:
            check = lfv.verify_stale_leader_write(
                role_key="l0/exec",
                active_leader_cid=current,
                active_rotation_seq=seq,
                attempted_leader_cid=old_cid,
                attempted_rotation_seq=old_seq,
            )
            assert check.ok is False
            assert check.error_code == lfv.STALE_LEADER_FENCED

    def test_to_dict_returns_defensive_copies(self) -> None:
        res = lfv.verify_quorum_lease_failover(
            role_key="l1/ops",
            previous_leader_cid="cid-old",
            previous_rotation_seq=1,
            candidate_leader_cid="cid-new",
            voters=["v1", "v2", "v3"],
            votes_for_candidate=["v1", "v2", "rogue"],
        )
        as_dict = res.to_dict()
        as_dict["directory_entries"][0]["lease_cid"] = "mutated"
        as_dict["violations"][0]["reason"] = "mutated"
        if as_dict["stale_write_result"] is not None:
            as_dict["stale_write_result"]["reason"] = "mutated"

        assert res.directory_entries[0]["lease_cid"] != "mutated"
        assert res.violations[0]["reason"] != "mutated"
        assert res.stale_write_result is not None
        assert res.stale_write_result.reason != "mutated"


class TestDirectoryLeaseVerifierIntegration:
    """Re-exports and verify_directory_lease_failover wiring."""

    def test_re_exports_present(self) -> None:
        assert dlv.STALE_LEADER_FENCED == lfv.STALE_LEADER_FENCED
        assert dlv.QUORUM_UNAVAILABLE == lfv.QUORUM_UNAVAILABLE
        assert dlv.SPLIT_BRAIN_DETECTED == lfv.SPLIT_BRAIN_DETECTED
        assert dlv.FailoverVerificationResult is lfv.FailoverVerificationResult
        assert dlv.StaleWriteCheckResult is lfv.StaleWriteCheckResult
        assert dlv.verify_quorum_lease_failover is lfv.verify_quorum_lease_failover
        assert dlv.verify_stale_leader_write is lfv.verify_stale_leader_write

    def test_verify_directory_lease_failover_end_to_end(self) -> None:
        res = dlv.verify_directory_lease_failover(
            role_key="l1/chief_of_staff",
            previous_leader_cid="cid-alpha",
            previous_rotation_seq=10,
            candidate_leader_cid="cid-beta",
            voters=["v1", "v2", "v3", "v4", "v5"],
            votes_for_candidate=["v1", "v2", "v3"],
            simulated_crash_utc="2027-01-01T12:00:00Z",
        )
        assert res.ok is True
        assert res.error_code == lfv.LEASE_FAILOVER_OK
        assert res.new_leader_cid == "cid-beta"
        assert res.new_rotation_seq == 11
        assert res.quorum_votes == 3
        assert res.quorum_required == 3
        assert res.split_brain_windows == 0
        assert res.stale_write_blocked is True
