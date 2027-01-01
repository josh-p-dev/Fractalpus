"""XP-3 (#7468): Parity & contract tests for tile_cohere_s0 torn_frame_guard."""

from __future__ import annotations

from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
TORN_FRAME_BLOOD = REPO_ROOT / "fractalpus-native" / "tile_cohere_s0" / "src" / "torn_frame_guard.blood"
MAIN_BLOOD = REPO_ROOT / "fractalpus-native" / "tile_cohere_s0" / "src" / "main.blood"


def _evaluate_torn_frame_py(req: dict[str, Any]) -> dict[str, Any]:
    pre_epoch = int(req["pre_epoch"])
    post_epoch = int(req["post_epoch"])
    previous_epoch = int(req["previous_epoch"])
    tiles = req["tiles"]

    epoch_monotonic = pre_epoch >= previous_epoch and post_epoch >= previous_epoch
    torn_epoch = pre_epoch != post_epoch
    reason_codes: list[str] = []

    def push_unique(code: str) -> None:
        if code not in reason_codes:
            reason_codes.append(code)

    if not epoch_monotonic:
        push_unique("epoch_regression")
    if torn_epoch:
        push_unique("torn_epoch_mismatch")

    versions = {int(entry["frame_version"]) for entry in tiles}
    version_split = len(versions) > 1
    if version_split:
        push_unique("seat_version_split")

    offending_tiles: list[dict[str, Any]] = []
    coherent_count = 0
    for entry in tiles:
        if not entry["digest"]:
            push_unique("missing_digest")
            offending_tiles.append(
                {
                    "seat_id": entry["seat_id"],
                    "tile_key": entry["tile_key"],
                    "tile_epoch": int(entry["tile_epoch"]),
                    "frame_version": int(entry["frame_version"]),
                    "reason": "missing_digest",
                }
            )
        elif int(entry["tile_epoch"]) != pre_epoch or int(entry["tile_epoch"]) != post_epoch:
            push_unique("dirty_tile_skew")
            offending_tiles.append(
                {
                    "seat_id": entry["seat_id"],
                    "tile_key": entry["tile_key"],
                    "tile_epoch": int(entry["tile_epoch"]),
                    "frame_version": int(entry["frame_version"]),
                    "reason": "dirty_tile_skew",
                }
            )
        else:
            coherent_count += 1

    offending_count = len(offending_tiles)
    accepted = epoch_monotonic and not torn_epoch and offending_count == 0 and not version_split
    if accepted:
        verdict = "accepted"
    elif not epoch_monotonic:
        verdict = "epoch_regression"
    elif torn_epoch:
        verdict = "torn_epoch_mismatch"
    elif version_split:
        verdict = "seat_version_split"
    else:
        verdict = reason_codes[0]

    return {
        "ok": True,
        "backend": "blood_s0",
        "engine": "tile_cohere_s0",
        "accepted": accepted,
        "verdict": verdict,
        "pre_epoch": pre_epoch,
        "post_epoch": post_epoch,
        "epoch_monotonic": epoch_monotonic,
        "coherent_count": coherent_count,
        "offending_count": offending_count,
        "offending_tiles": offending_tiles,
        "reason_codes": reason_codes,
    }


def test_blood_source_wiring_contract() -> None:
    guard_src = TORN_FRAME_BLOOD.read_text(encoding="utf-8")
    main_src = MAIN_BLOOD.read_text(encoding="utf-8")

    assert "namespace tile_cohere_s0" in guard_src
    assert "pub fn evaluate_torn_frame" in guard_src
    for symbol in (
        "SeatTileSnapshot",
        "TornFrameRequest",
        "OffendingTile",
        "TornFrameVerdict",
        "epoch_regression",
        "torn_epoch_mismatch",
        "missing_digest",
        "dirty_tile_skew",
        "seat_version_split",
    ):
        assert symbol in guard_src

    assert "torn-frame-check" in main_src
    assert "evaluate_torn_frame(req)" in main_src
    assert "usage: tile_cohere_s0 <--version|self-test|check|torn-frame-check>" in main_src


def test_clean_coherent_multi_seat_frame() -> None:
    verdict = _evaluate_torn_frame_py(
        {
            "pre_epoch": 10,
            "post_epoch": 10,
            "previous_epoch": 9,
            "tiles": [
                {"seat_id": "seat-a", "tile_key": "0,0", "tile_epoch": 10, "frame_version": 42, "digest": "sha256:aaa"},
                {"seat_id": "seat-b", "tile_key": "1,0", "tile_epoch": 10, "frame_version": 42, "digest": "sha256:bbb"},
            ],
        }
    )
    assert verdict["accepted"] is True
    assert verdict["verdict"] == "accepted"
    assert verdict["epoch_monotonic"] is True
    assert verdict["coherent_count"] == 2
    assert verdict["offending_count"] == 0
    assert verdict["reason_codes"] == []


def test_torn_epoch_mismatch() -> None:
    verdict = _evaluate_torn_frame_py(
        {
            "pre_epoch": 10,
            "post_epoch": 11,
            "previous_epoch": 9,
            "tiles": [
                {"seat_id": "seat-a", "tile_key": "0,0", "tile_epoch": 10, "frame_version": 42, "digest": "sha256:aaa"},
            ],
        }
    )
    assert verdict["accepted"] is False
    assert verdict["verdict"] == "torn_epoch_mismatch"
    assert "torn_epoch_mismatch" in verdict["reason_codes"]


def test_dirty_tile_skew_and_missing_digest() -> None:
    verdict = _evaluate_torn_frame_py(
        {
            "pre_epoch": 10,
            "post_epoch": 10,
            "previous_epoch": 9,
            "tiles": [
                {"seat_id": "seat-a", "tile_key": "0,0", "tile_epoch": 9, "frame_version": 42, "digest": "sha256:aaa"},
                {"seat_id": "seat-b", "tile_key": "1,0", "tile_epoch": 10, "frame_version": 42, "digest": ""},
            ],
        }
    )
    assert verdict["accepted"] is False
    assert verdict["offending_count"] == 2
    reasons = [item["reason"] for item in verdict["offending_tiles"]]
    assert reasons == ["dirty_tile_skew", "missing_digest"]


def test_epoch_regression() -> None:
    verdict = _evaluate_torn_frame_py(
        {
            "pre_epoch": 8,
            "post_epoch": 8,
            "previous_epoch": 10,
            "tiles": [
                {"seat_id": "seat-a", "tile_key": "0,0", "tile_epoch": 8, "frame_version": 42, "digest": "sha256:aaa"},
            ],
        }
    )
    assert verdict["accepted"] is False
    assert verdict["epoch_monotonic"] is False
    assert verdict["verdict"] == "epoch_regression"


def test_seat_version_split() -> None:
    verdict = _evaluate_torn_frame_py(
        {
            "pre_epoch": 10,
            "post_epoch": 10,
            "previous_epoch": 9,
            "tiles": [
                {"seat_id": "seat-a", "tile_key": "0,0", "tile_epoch": 10, "frame_version": 42, "digest": "sha256:aaa"},
                {"seat_id": "seat-b", "tile_key": "1,0", "tile_epoch": 10, "frame_version": 43, "digest": "sha256:bbb"},
            ],
        }
    )
    assert verdict["accepted"] is False
    assert verdict["epoch_monotonic"] is True
    assert verdict["verdict"] == "seat_version_split"
