"""Tests for staged SmartScript pack canary rollout & automatic lockfile rollback."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.smartscripts import canary as smartscripts_canary
from fractalpus.smartscripts.pack_rollout_controller import (
    STATE_CANARY,
    STATE_PROMOTED,
    STATE_ROLLED_BACK,
    PackRolloutController,
    PackRolloutError,
    evaluate_pack_canary_rollout,
)

PREVIOUS_SHA256 = "a" * 64
CANDIDATE_SHA256 = "b" * 64
OTHER_SHA256 = "c" * 64


def _write_lockfile(path: Path, packs: dict[str, object]) -> Path:
    path.write_text(json.dumps({"packs": packs}, indent=2, sort_keys=True), encoding="utf-8")
    return path


def _read_lockfile(path: Path) -> dict[str, object]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_canary_wiring_exposes_pack_rollout_controller_and_helper() -> None:
    assert hasattr(smartscripts_canary, "PackRolloutController")
    assert hasattr(smartscripts_canary, "evaluate_pack_canary_rollout")
    assert smartscripts_canary.PackRolloutController is PackRolloutController
    assert smartscripts_canary.evaluate_pack_canary_rollout is evaluate_pack_canary_rollout
    assert callable(smartscripts_canary.PackRolloutController)
    assert callable(smartscripts_canary.evaluate_pack_canary_rollout)
    assert "PackRolloutController" in smartscripts_canary.__all__
    assert "evaluate_pack_canary_rollout" in smartscripts_canary.__all__


def test_three_of_five_failures_rolls_back_lockfile_and_emits_receipt(tmp_path: Path) -> None:
    lockfile = _write_lockfile(
        tmp_path / "depot.lock.json",
        {
            "alpha-pack": {"sha256": PREVIOUS_SHA256, "version": "1.0.0"},
            "beta-pack": {"sha256": OTHER_SHA256, "version": "2.0.0"},
        },
    )
    state_dir = tmp_path / "rollouts"
    controller = PackRolloutController(lockfile_path=lockfile, state_dir=state_dir)

    staged = controller.stage_rollout(
        "alpha-pack",
        candidate_sha256=CANDIDATE_SHA256,
        min_samples=5,
        failure_rate_threshold=0.5,
    )
    assert staged.state == STATE_CANARY
    assert staged.previous_sha256 == PREVIOUS_SHA256
    assert staged.candidate_sha256 == CANDIDATE_SHA256
    assert _read_lockfile(lockfile)["packs"]["alpha-pack"]["sha256"] == CANDIDATE_SHA256

    record = evaluate_pack_canary_rollout(
        lockfile,
        "alpha-pack",
        [True, False, True, False, False],
        state_dir=state_dir,
    )
    assert record.state == STATE_ROLLED_BACK
    assert record.previous_sha256 == PREVIOUS_SHA256
    assert record.candidate_sha256 == CANDIDATE_SHA256
    assert record.receipt_path is not None

    lock_after = _read_lockfile(lockfile)
    assert lock_after["packs"]["alpha-pack"]["sha256"] == PREVIOUS_SHA256
    assert lock_after["packs"]["alpha-pack"]["version"] == "1.0.0"
    assert lock_after["packs"]["beta-pack"]["sha256"] == OTHER_SHA256

    receipt_path = Path(record.receipt_path)
    assert receipt_path.is_file()
    assert receipt_path.parent == state_dir / "receipts"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["pack_id"] == "alpha-pack"
    assert receipt["action"] == "rollback"
    assert receipt["state"] == STATE_ROLLED_BACK
    assert receipt["previous_sha256"] == PREVIOUS_SHA256
    assert receipt["candidate_sha256"] == CANDIDATE_SHA256
    assert receipt["active_sha256"] == PREVIOUS_SHA256
    assert receipt["total_samples"] == 5
    assert receipt["failed_samples"] == 3
    assert receipt["failure_rate"] == pytest.approx(0.6)
    assert receipt["timestamp_utc"]


def test_five_of_five_green_promotes_and_preserves_candidate_digest(tmp_path: Path) -> None:
    lockfile = _write_lockfile(
        tmp_path / "depot.lock.json",
        {"alpha-pack": PREVIOUS_SHA256},
    )
    state_dir = tmp_path / "rollouts"
    controller = PackRolloutController(lockfile_path=lockfile, state_dir=state_dir)
    controller.stage_rollout(
        "alpha-pack",
        candidate_sha256=CANDIDATE_SHA256,
        min_samples=5,
        failure_rate_threshold=0.5,
    )

    record = controller.evaluate_rollout("alpha-pack", [True, True, True, True, True])
    assert record.state == STATE_PROMOTED
    assert record.receipt_path is not None
    assert _read_lockfile(lockfile)["packs"]["alpha-pack"] == CANDIDATE_SHA256

    receipt = json.loads(Path(record.receipt_path).read_text(encoding="utf-8"))
    assert receipt["action"] == "promote"
    assert receipt["state"] == STATE_PROMOTED
    assert receipt["active_sha256"] == CANDIDATE_SHA256
    assert receipt["total_samples"] == 5
    assert receipt["failed_samples"] == 0
    assert receipt["failure_rate"] == 0.0


def test_insufficient_samples_remains_in_canary_state(tmp_path: Path) -> None:
    lockfile = _write_lockfile(
        tmp_path / "depot.lock.json",
        {"alpha-pack": {"sha256": PREVIOUS_SHA256}},
    )
    state_dir = tmp_path / "rollouts"
    controller = PackRolloutController(lockfile_path=lockfile, state_dir=state_dir)
    controller.stage_rollout("alpha-pack", candidate_sha256=CANDIDATE_SHA256, min_samples=5)

    record = controller.evaluate_rollout("alpha-pack", [False, False])
    assert record.state == STATE_CANARY
    assert len(record.samples) == 2
    assert record.receipt_path is None
    assert _read_lockfile(lockfile)["packs"]["alpha-pack"]["sha256"] == CANDIDATE_SHA256


@pytest.mark.parametrize(
    "packs",
    [
        {},
        {"alpha-pack": {"sha256": "not-a-valid-sha256"}},
        {"alpha-pack": {"sha256": ""}},
        {"alpha-pack": {"version": "1.0.0"}},
        {"alpha-pack": "deadbeef"},
    ],
)
def test_corrupt_or_missing_prior_digest_fails_closed(
    tmp_path: Path,
    packs: dict[str, object],
) -> None:
    lockfile = _write_lockfile(tmp_path / "depot.lock.json", packs)
    before_bytes = lockfile.read_bytes()
    controller = PackRolloutController(lockfile_path=lockfile, state_dir=tmp_path / "rollouts")

    with pytest.raises(PackRolloutError):
        controller.stage_rollout("alpha-pack", candidate_sha256=CANDIDATE_SHA256)

    assert lockfile.read_bytes() == before_bytes


def test_idempotent_evaluations_and_terminal_transitions(tmp_path: Path) -> None:
    lockfile = _write_lockfile(
        tmp_path / "depot.lock.json",
        {"alpha-pack": {"sha256": PREVIOUS_SHA256}},
    )
    state_dir = tmp_path / "rollouts"
    controller = PackRolloutController(lockfile_path=lockfile, state_dir=state_dir)
    controller.stage_rollout("alpha-pack", candidate_sha256=CANDIDATE_SHA256, min_samples=5)

    rolled_back = controller.evaluate_rollout("alpha-pack", [False, False, False, True, True])
    assert rolled_back.state == STATE_ROLLED_BACK
    lock_bytes_after_rb = lockfile.read_bytes()
    lock_mtime_after_rb = lockfile.stat().st_mtime_ns
    receipt_path = Path(rolled_back.receipt_path)
    receipt_bytes_after_rb = receipt_path.read_bytes()

    again_eval = controller.evaluate_rollout("alpha-pack", [True, True, True, True, True])
    again_rb = controller.rollback("alpha-pack", reason="duplicate")
    again_promote = controller.promote("alpha-pack", reason="should_noop")

    for rec in (again_eval, again_rb, again_promote):
        assert rec.state == STATE_ROLLED_BACK
        assert rec.receipt_path == rolled_back.receipt_path
    assert lockfile.read_bytes() == lock_bytes_after_rb
    assert lockfile.stat().st_mtime_ns == lock_mtime_after_rb
    assert receipt_path.read_bytes() == receipt_bytes_after_rb


def test_canary_entrypoint_evaluates_pack_rollout_and_cli_help(tmp_path: Path) -> None:
    from fractalpus.smartscripts import __main__ as smartscripts_main

    lockfile = _write_lockfile(
        tmp_path / "depot.lock.json",
        {"alpha-pack": {"sha256": PREVIOUS_SHA256}},
    )
    state_dir = tmp_path / "rollouts"
    controller = PackRolloutController(lockfile_path=lockfile, state_dir=state_dir)
    controller.stage_rollout("alpha-pack", candidate_sha256=CANDIDATE_SHA256, min_samples=5)

    canary = smartscripts_canary.SmartScriptCanary(repo_root=tmp_path)
    record = canary.evaluate_pack_rollout(
        lockfile,
        "alpha-pack",
        [True, True, True, True, True],
        state_dir=state_dir,
    )
    assert record.state == STATE_PROMOTED
    assert _read_lockfile(lockfile)["packs"]["alpha-pack"]["sha256"] == CANDIDATE_SHA256

    assert hasattr(smartscripts_main, "main")
    assert smartscripts_main.main(["--help"]) == 0

