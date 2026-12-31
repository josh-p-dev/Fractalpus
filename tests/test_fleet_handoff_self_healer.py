"""Behavioral tests for cross-project handoff airlock and fleet self-healer."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from fractalpus.fleet.cross_project_handoff import (
    BucketAAirlockError,
    CrossProjectHandoffRelay,
    HandoffIntegrityError,
    HandoffPackage,
    HandoffReceipt,
    TaskHandoffEnvelope,
    package_handoff,
    verify_handoff_package,
)
from fractalpus.fleet.self_healer import (
    FleetSelfHealer,
    classify_ci_failure,
    parse_lock_pid,
)


def _synthetic_win_user_path() -> str:
    return "C" + ":\\" + "Users" + "\\alice\\secret.txt"


def _synthetic_posix_user_path() -> str:
    return "/" + "Users" + "/alice/secret.txt"


def test_package_handoff_roundtrip_and_verify(tmp_path: Path) -> None:
    out = tmp_path / "pkg.json"
    pkg = package_handoff(
        source_repo="josh-p-dev/Fractalpus",
        target_repo="josh-p-dev/Smartscript-Depot",
        release_tag="v1.2.3",
        expected_version="1.2.3",
        source_visibility="private",
        target_visibility="private",
        artifacts=["dist/app.whl"],
        context_payload={"note": "clean handoff"},
        package_id="pkg-test-001",
        output_path=out,
    )
    assert out.is_file()
    verified = verify_handoff_package(
        out,
        expected_version="1.2.3",
        expected_release_tag="v1.2.3",
    )
    assert verified.package_id == pkg.package_id
    assert verified.content_sha256 == pkg.content_sha256


def test_handoff_from_dict_rejects_missing_or_blank_fields() -> None:
    with pytest.raises(HandoffIntegrityError):
        TaskHandoffEnvelope.from_dict({"handoff_id": "h-1"})

    with pytest.raises(HandoffIntegrityError):
        HandoffReceipt.from_dict(
            {
                "receipt_id": "   ",
                "handoff_id": "h-1",
                "correlation_id": "c-1",
                "source_repo": "a/b",
                "target_repo": "c/d",
                "status": "accepted",
                "summary": "ok",
            }
        )

    with pytest.raises(HandoffIntegrityError):
        HandoffPackage.from_dict(
            {
                "package_id": "p-1",
                "source_repo": "a/b",
                "source_visibility": "private",
                "target_repo": "c/d",
                "target_visibility": "private",
                "release_tag": "v1.0.0",
                "expected_version": None,
            }
        )


def test_airlock_rejects_bucket_a_path_leaks_and_private_to_public(tmp_path: Path) -> None:
    relay = CrossProjectHandoffRelay()
    with pytest.raises(BucketAAirlockError) as exc_win:
        relay.dispatch_handoff(
            source_repo="josh-p-dev/Fractalpus",
            target_repo_path=tmp_path / "target",
            task_title="Leak test",
            task_instructions=f"See {_synthetic_win_user_path()}",
        )
    assert any(v.rule_id == "LOCAL_PATH_WINDOWS_USERS" for v in exc_win.value.violations)
    assert not (tmp_path / "target").exists()

    with pytest.raises(BucketAAirlockError) as exc_posix:
        relay.dispatch_handoff(
            source_repo="josh-p-dev/Fractalpus",
            target_repo_path=tmp_path / "target2",
            task_title="Leak test posix",
            task_instructions=f"See {_synthetic_posix_user_path()}",
        )
    assert any(v.rule_id == "LOCAL_PATH_POSIX_USERS" for v in exc_posix.value.violations)

    with pytest.raises(BucketAAirlockError) as exc_vis:
        package_handoff(
            source_repo="org/private-repo",
            target_repo="org/public-repo",
            release_tag="v1.0.0",
            expected_version="1.0.0",
            source_visibility="private",
            target_visibility="public",
        )
    assert any(v.rule_id == "AIRGAP_PRIVATE_TO_PUBLIC" for v in exc_vis.value.violations)


def test_self_healer_lock_fail_closed_for_live_and_unparseable(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    live_lock = ops_dir / "live.lock"
    live_lock.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    bad_lock = ops_dir / "bad.lock"
    bad_lock.write_text("not-a-pid", encoding="utf-8")

    assert parse_lock_pid("pid=42") == 42
    assert parse_lock_pid("not-a-pid") is None

    healer = FleetSelfHealer()
    receipt = healer.heal_fleet([tmp_path])
    assert receipt.locks_reclaimed == 0
    assert receipt.locks_protected_fail_closed == 2
    assert live_lock.exists()
    assert bad_lock.exists()


def test_self_healer_ci_classification_and_retry_budget(tmp_path: Path) -> None:
    cls_det, _ = classify_ci_failure("AssertionError: expected 1 == 2; timeout")
    assert cls_det == "deterministic"
    cls_tr, _ = classify_ci_failure("HTTP 503 Service Unavailable")
    assert cls_tr == "transient"

    healer = FleetSelfHealer(max_ci_retries=1)
    failures = {
        tmp_path.name: [
            {"run_id": "run-det", "failure_text": "AssertionError: boom"},
            {"run_id": "run-tr", "failure_text": "502 Bad Gateway"},
        ]
    }
    first = healer.heal_fleet([tmp_path], ci_failures=failures)
    assert first.ci_skipped_deterministic == 1
    assert first.ci_retried == 1

    second = healer.heal_fleet([tmp_path], ci_failures=failures)
    assert second.ci_retried == 0
    tr_statuses = [c.status for c in second.repos[0].ci if c.run_id == "run-tr"]
    assert tr_statuses == ["retry_budget_exhausted"]
