"""Behavioral & adversarial falsification tests for EP-3 #8810 session replay verifier."""

from __future__ import annotations

import pathlib

import pytest

from fractalpus.desktop_pool.session_checkpoint_ledger import SessionCheckpointLedger
from fractalpus.desktop_pool.session_replay_verifier import (
    GENESIS_CHAIN_SHA384,
    ChainedReplayStepDigest,
    ReplayStepSnapshot,
    build_replay_digest_chain,
    compute_bytes_sha384,
    compute_canonical_sha384,
    verify_digest_chains,
    verify_replay_determinism,
)


def _sample_steps() -> list[ReplayStepSnapshot]:
    return [
        ReplayStepSnapshot(
            seat_id="seat-a",
            step_index=0,
            frame_sha384=compute_bytes_sha384(b"frame-a-0"),
            uia_tree_sha384=compute_canonical_sha384({"node": "root", "seat": "a", "i": 0}),
            metadata={"viewport": "1280x720"},
        ),
        ReplayStepSnapshot(
            seat_id="seat-b",
            step_index=1,
            frame_sha384=compute_bytes_sha384(b"frame-b-1"),
            uia_tree_sha384=compute_canonical_sha384({"node": "root", "seat": "b", "i": 1}),
        ),
        ReplayStepSnapshot(
            seat_id="seat-a",
            step_index=2,
            frame_sha384=compute_bytes_sha384(b"frame-a-2"),
            uia_tree_sha384=compute_canonical_sha384({"node": "root", "seat": "a", "i": 2}),
        ),
    ]


def test_identical_multi_seat_replay_is_deterministic() -> None:
    steps = _sample_steps()
    golden = build_replay_digest_chain(steps)
    assert len(golden) == 3
    assert golden[0].prev_chain_sha384 == GENESIS_CHAIN_SHA384
    assert golden[1].prev_chain_sha384 == golden[0].chain_sha384

    result = verify_replay_determinism(golden, steps)
    assert result.deterministic is True
    assert result.reason == ""
    assert result.checked_steps == 3
    assert result.golden_length == 3
    assert result.candidate_length == 3
    assert result.golden_head_sha384 == golden[-1].chain_sha384
    assert result.candidate_head_sha384 == golden[-1].chain_sha384
    assert result.first_divergence_step is None
    assert result.first_divergence_seat_id is None


def test_single_byte_frame_or_uia_flip_fails_closed() -> None:
    steps = _sample_steps()
    golden = build_replay_digest_chain(steps)

    flipped_frame = list(steps)
    flipped_frame[1] = ReplayStepSnapshot(
        seat_id="seat-b",
        step_index=1,
        frame_sha384=compute_bytes_sha384(b"frame-b-1!"),
        uia_tree_sha384=steps[1].uia_tree_sha384,
    )
    res_frame = verify_replay_determinism(golden, flipped_frame)
    assert res_frame.deterministic is False
    assert res_frame.reason == "frame_or_uia_digest_mismatch"
    assert res_frame.first_divergence_step == 1
    assert res_frame.first_divergence_seat_id == "seat-b"

    flipped_uia = list(steps)
    flipped_uia[2] = ReplayStepSnapshot(
        seat_id="seat-a",
        step_index=2,
        frame_sha384=steps[2].frame_sha384,
        uia_tree_sha384=compute_canonical_sha384({"node": "root", "seat": "a", "i": 3}),
    )
    res_uia = verify_replay_determinism(golden, flipped_uia)
    assert res_uia.deterministic is False
    assert res_uia.reason == "frame_or_uia_digest_mismatch"
    assert res_uia.first_divergence_step == 2
    assert res_uia.first_divergence_seat_id == "seat-a"


def test_seat_order_mismatch_fails_closed() -> None:
    steps = _sample_steps()
    golden = build_replay_digest_chain(steps)

    swapped = [
        ReplayStepSnapshot(
            seat_id="seat-b",
            step_index=0,
            frame_sha384=steps[0].frame_sha384,
            uia_tree_sha384=steps[0].uia_tree_sha384,
        ),
        steps[1],
        steps[2],
    ]
    res = verify_replay_determinism(golden, swapped)
    assert res.deterministic is False
    assert res.reason == "seat_order_mismatch"
    assert res.first_divergence_step == 0
    assert res.first_divergence_seat_id == "seat-b"


def test_length_mismatch_truncated_and_extended_fail_closed() -> None:
    steps = _sample_steps()
    golden = build_replay_digest_chain(steps)

    res_short = verify_replay_determinism(golden, steps[:2])
    assert res_short.deterministic is False
    assert res_short.reason == "length_mismatch"
    assert res_short.first_divergence_step == 2
    assert res_short.first_divergence_seat_id == "seat-a"

    extended = [
        *steps,
        ReplayStepSnapshot(
            seat_id="seat-c",
            step_index=3,
            frame_sha384=compute_bytes_sha384(b"frame-c-3"),
            uia_tree_sha384=compute_canonical_sha384({"node": "root", "seat": "c", "i": 3}),
        ),
    ]
    res_long = verify_replay_determinism(golden, extended)
    assert res_long.deterministic is False
    assert res_long.reason == "length_mismatch"
    assert res_long.first_divergence_step == 3
    assert res_long.first_divergence_seat_id == "seat-c"


@pytest.mark.parametrize(
    "bad_digest",
    [
        "",
        "abcd",
        "z" * 96,
        "A" * 96,
    ],
)
def test_malformed_digests_fail_closed(bad_digest: str) -> None:
    steps = _sample_steps()
    golden = build_replay_digest_chain(steps)

    bad_candidate = [
        ReplayStepSnapshot(
            seat_id="seat-a",
            step_index=0,
            frame_sha384=bad_digest,
            uia_tree_sha384=steps[0].uia_tree_sha384,
        )
    ]
    res = verify_replay_determinism(golden, bad_candidate)
    assert res.deterministic is False
    assert res.reason == "invalid_candidate_digest"
    assert res.first_divergence_step == 0
    assert res.first_divergence_seat_id == "seat-a"


def test_tampered_chain_link_fails_closed() -> None:
    steps = _sample_steps()
    golden = build_replay_digest_chain(steps)
    tampered = list(golden)
    tampered[1] = ChainedReplayStepDigest(
        seat_id=golden[1].seat_id,
        step_index=golden[1].step_index,
        frame_sha384=golden[1].frame_sha384,
        uia_tree_sha384=golden[1].uia_tree_sha384,
        prev_chain_sha384="1" * 96,
        chain_sha384=golden[1].chain_sha384,
    )
    res = verify_digest_chains(tampered, golden)
    assert res.deterministic is False
    assert res.reason == "chain_link_mismatch"
    assert res.first_divergence_step == 1
    assert res.first_divergence_seat_id == "seat-b"


def test_round_trip_to_dict_from_dict() -> None:
    steps = _sample_steps()
    rehydrated_steps = [ReplayStepSnapshot.from_dict(s.to_dict()) for s in steps]
    golden = build_replay_digest_chain(steps)
    rehydrated_chain = [ChainedReplayStepDigest.from_dict(c.to_dict()) for c in golden]

    res = verify_replay_determinism(rehydrated_chain, rehydrated_steps)
    assert res.deterministic is True
    assert res.to_dict()["deterministic"] is True


def test_ledger_additive_wiring_and_sha256_integrity_intact() -> None:
    ledger = SessionCheckpointLedger()
    ledger.record(
        seat_id="seat-a",
        lease_id="lease-1",
        holder_cid="cid-1",
        epoch=1,
        recorded_at_ms=100,
        state={"phase": "ok"},
        persist=False,
    )
    report = ledger.verify()
    assert report.ok is True

    steps = _sample_steps()
    golden = ledger.build_frame_replay_chain(steps)
    res = ledger.verify_replay_steps(golden, steps)
    assert res.deterministic is True


def test_verifier_module_uses_sha384_only() -> None:
    source = (
        pathlib.Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "desktop_pool"
        / "session_replay_verifier.py"
    ).read_text(encoding="utf-8").lower()
    assert "hashlib.sha384" in source
    assert "sha1" not in source
    assert "md5" not in source
    assert "sha256" not in source
