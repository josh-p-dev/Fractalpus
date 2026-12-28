"""Unit tests for the ``main_ci_red_release_stall`` System-0 probe."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.autopilot.proprioception.probes import collect_proprioception_snapshot
from fractalpus.autopilot.proprioception.release_stall_probe import (
    PROBE_NAME,
    probe_main_ci_red_release_stall,
    reset_release_stall_dedup,
)


@pytest.fixture(autouse=True)
def _clean_dedup() -> None:
    reset_release_stall_dedup()
    yield
    reset_release_stall_dedup()


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _red_state(
    *,
    head_sha: str = "a" * 40,
    next_version: str = "1.2.3",
    age_minutes: float = 35.0,
    conclusion: str = "failure",
) -> dict[str, object]:
    return {
        "target_sha": head_sha,
        "next_version": next_version,
        "oldest_user_facing_age_minutes": age_minutes,
        "ci_status": {
            "ok": conclusion == "success",
            "status": "completed",
            "conclusion": conclusion,
            "head_sha": head_sha,
            "reason": "ci_failed" if conclusion == "failure" else "ok",
        },
    }


def test_fires_at_5_plus_minutes_red_ci(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    sha = "1" * 40
    _write_json(
        ops / "release_train_subsystem_state.json",
        _red_state(head_sha=sha, next_version="2.0.1", age_minutes=5.0),
    )

    sig = probe_main_ci_red_release_stall(ops)
    assert sig.probe == PROBE_NAME
    assert sig.severity_hint == "high"
    assert sig.metrics["alert_fired"] is True
    assert sig.metrics["priority"] == "P0"
    assert sig.metrics["alert_target"] == "@l0"
    assert "[P0 -> @l0]" in sig.summary
    assert sig.metrics["deduplicated"] is False
    assert sig.metrics["head_sha"] == sha
    assert sig.metrics["next_version"] == "2.0.1"
    assert sig.metrics["oldest_user_facing_age_minutes"] == 5.0
    assert sig.metrics["threshold_minutes"] == 5.0
    assert sig.metrics["ci_conclusion"] == "failure"
    assert sig.metrics["source"] == "release_train_subsystem_state.json"
    assert len(sig.metrics["breaches"]) == 1


def test_stays_silent_on_green_ci(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    _write_json(
        ops / "release_train_subsystem_state.json",
        _red_state(age_minutes=90.0, conclusion="success"),
    )

    sig = probe_main_ci_red_release_stall(ops)
    assert sig.probe == PROBE_NAME
    assert sig.severity_hint == "info"
    assert sig.metrics["alert_fired"] is False
    assert sig.metrics["breaches"] == []


def test_stays_silent_below_5_minutes(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    _write_json(
        ops / "release_train_subsystem_state.json",
        _red_state(age_minutes=4.9, conclusion="failure"),
    )

    sig = probe_main_ci_red_release_stall(ops)
    assert sig.probe == PROBE_NAME
    assert sig.severity_hint == "info"
    assert sig.metrics["alert_fired"] is False
    assert sig.metrics["breaches"] == []


def test_deduplicates_and_refires_on_new_sha_or_version(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    sha_1 = "a" * 40
    sha_2 = "b" * 40

    # First alert fires.
    _write_json(
        ops / "release_train_subsystem_state.json",
        _red_state(head_sha=sha_1, next_version="1.2.3", age_minutes=40.0),
    )
    first = probe_main_ci_red_release_stall(ops)
    assert first.severity_hint == "high"
    assert first.metrics["alert_fired"] is True

    # Identical (head_sha, next_version) is deduplicated.
    second = probe_main_ci_red_release_stall(ops)
    assert second.severity_hint == "info"
    assert second.metrics["alert_fired"] is False
    assert second.metrics["deduplicated"] is True
    assert second.metrics["breaches"] == []

    # New head_sha re-fires.
    _write_json(
        ops / "release_train_subsystem_state.json",
        _red_state(head_sha=sha_2, next_version="1.2.3", age_minutes=45.0),
    )
    third = probe_main_ci_red_release_stall(ops)
    assert third.severity_hint == "high"
    assert third.metrics["alert_fired"] is True
    assert third.metrics["head_sha"] == sha_2

    # New next_version with same head_sha re-fires.
    _write_json(
        ops / "release_train_subsystem_state.json",
        _red_state(head_sha=sha_2, next_version="1.2.4", age_minutes=50.0),
    )
    fourth = probe_main_ci_red_release_stall(ops)
    assert fourth.severity_hint == "high"
    assert fourth.metrics["alert_fired"] is True
    assert fourth.metrics["next_version"] == "1.2.4"


def test_handles_missing_and_malformed_state_files(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"

    # Missing .ops directory altogether.
    sig_missing = probe_main_ci_red_release_stall(ops)
    assert sig_missing.severity_hint == "info"
    assert sig_missing.metrics["alert_fired"] is False
    assert sig_missing.metrics["breaches"] == []

    # Malformed JSON falls through gracefully.
    ops.mkdir(parents=True)
    (ops / "release_train_subsystem_state.json").write_text("{not valid json", encoding="utf-8")
    sig_bad = probe_main_ci_red_release_stall(ops)
    assert sig_bad.severity_hint == "info"
    assert sig_bad.metrics["alert_fired"] is False

    # Non-dict JSON payload falls through gracefully.
    (ops / "release_train_state.json").write_text("[1, 2, 3]", encoding="utf-8")
    sig_list = probe_main_ci_red_release_stall(ops)
    assert sig_list.severity_hint == "info"
    assert sig_list.metrics["alert_fired"] is False


def test_supports_nested_envelope_and_wired_into_snapshot(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    sha = "c" * 40
    _write_json(
        ops / "release_train.json",
        {"release_train": _red_state(head_sha=sha, next_version="3.0.0", age_minutes=60.0)},
    )

    snap = collect_proprioception_snapshot(tmp_path)
    smap = {s.probe: s for s in snap.signals}
    assert PROBE_NAME in smap
    sig = smap[PROBE_NAME]
    assert sig.severity_hint == "high"
    assert sig.metrics["alert_fired"] is True
    assert sig.metrics["head_sha"] == sha
    assert sig.metrics["next_version"] == "3.0.0"
    assert sig.metrics["source"] == "release_train.json"
