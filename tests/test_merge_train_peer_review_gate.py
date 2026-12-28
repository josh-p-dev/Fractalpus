"""Behavioral tests for the Merge-Train v2 peer-review receipt/lock gate."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any, Sequence

from fractalpus.autopilot.merge_train_v2 import (
    MergeTrainDaemonV2,
    MergeVerifyPipeline,
    evaluate_peer_review_gate,
    evaluate_pr_eligibility,
)


def _ok(stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr=stderr)


def _make_pr(
    number: int,
    *,
    files: list[str],
    head_sha: str = "abcdef1234567890abcdef1234567890abcdef12",
    reviews: list[dict[str, Any]] | None = None,
    comments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"PR #{number}",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        "headRefName": f"feat/pr-{number}",
        "headRefOid": head_sha,
        "files": [{"path": p} for p in files],
        "createdAt": "2026-12-28T10:00:00Z",
        "body": "",
        "reviews": reviews or [],
        "comments": comments or [],
    }


def _configure_high_risk(repo_dir: Path, globs: list[str]) -> None:
    ops = repo_dir / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "fractalpus.json").write_text(
        json.dumps({"merge_train": {"high_risk_globs": globs}}),
        encoding="utf-8",
    )


def _five_files() -> list[str]:
    return [f"src/mod_{i}.py" for i in range(5)]


def test_five_file_pr_with_fail_receipt_is_blocked_in_gate_and_daemon(tmp_path: Path) -> None:
    receipts_dir = tmp_path / ".ops" / "peer_review_receipts"
    receipts_dir.mkdir(parents=True)
    head_sha = "1111111222222233333333444444445555555566"
    (receipts_dir / "pr-3555.json").write_text(
        json.dumps(
            {
                "pr": 3555,
                "head_sha": head_sha,
                "status": "completed",
                "verdict": "FAIL",
            }
        ),
        encoding="utf-8",
    )

    pr = _make_pr(3555, files=_five_files(), head_sha=head_sha)
    pr_ev = evaluate_pr_eligibility(pr)

    allowed, outcome, reason, payload = evaluate_peer_review_gate(pr_ev, tmp_path)
    assert allowed is False
    assert outcome == "FAIL"
    assert reason == "peer_review_failed"
    assert payload["requires_check"] is True
    assert payload["fail_sources"] == ["pr-3555.json"]

    pipeline = MergeVerifyPipeline(tmp_path, enable_bon_mav=False, enable_phase4_gate=False)
    verdict = pipeline.verify(pr_ev)
    assert verdict.approved is False
    assert verdict.blocked_stage == "peer_review_gate"
    assert verdict.reason == "peer_review_failed"
    assert verdict.escalation_reason == "peer_review_failed"

    commands_seen: list[list[str]] = []

    def fake_runner(cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
        cmd_list = list(cmd)
        commands_seen.append(cmd_list)
        if cmd_list[:3] == ["gh", "pr", "list"]:
            return _ok(json.dumps([pr]))
        return _ok()

    daemon = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=False, runner=fake_runner, emit_comms=False)
    res = daemon.run_once()
    assert res.merged_prs == []
    assert all(c[:3] != ["gh", "pr", "merge"] for c in commands_seen)
    assert res.skipped_prs[0]["reason"] == "peer_review_failed"
    assert res.escalations[0]["blocked_stage"] == "peer_review_gate"


def test_high_risk_four_file_pr_with_pending_lock_is_held(tmp_path: Path) -> None:
    _configure_high_risk(tmp_path, ["hooks/**"])
    ops = tmp_path / ".ops"
    (ops / "peer_review_pr-3556.lock").write_text(
        json.dumps({"pr_number": 3556, "status": "in_progress"}),
        encoding="utf-8",
    )

    pr = _make_pr(
        3556,
        files=["hooks/guard.py", "a.py", "b.py", "c.py"],
        head_sha="2222222333333344444444555555556666666677",
    )
    pr_ev = evaluate_pr_eligibility(pr)

    allowed, outcome, reason, payload = evaluate_peer_review_gate(pr_ev, tmp_path)
    assert allowed is False
    assert outcome == "HOLD"
    assert reason == "peer_review_pending"
    assert payload["high_risk_files"] == ["hooks/guard.py"]

    pipeline = MergeVerifyPipeline(tmp_path, enable_bon_mav=False, enable_phase4_gate=False)
    verdict = pipeline.verify(pr_ev)
    assert verdict.approved is False
    assert verdict.blocked_stage == "peer_review_gate"
    assert verdict.reason == "peer_review_pending"
    assert verdict.repair_packet is not None
    assert verdict.repair_packet["verdict"] == "HOLD"


def test_empty_lock_file_holds_pr_fail_closed(tmp_path: Path) -> None:
    receipts_dir = tmp_path / ".ops" / "peer_review_receipts"
    receipts_dir.mkdir(parents=True)
    (receipts_dir / "pr-4001.lock").write_text("", encoding="utf-8")

    pr_ev = evaluate_pr_eligibility(_make_pr(4001, files=_five_files()))
    allowed, outcome, reason, _ = evaluate_peer_review_gate(pr_ev, tmp_path)
    assert allowed is False
    assert outcome == "HOLD"
    assert reason == "peer_review_pending"


def test_stale_pass_for_old_sha_does_not_override_current_fail_or_pending(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    old_sha = "aaaaaaa111111122222223333333444444455555"
    new_sha = "bbbbbbb111111122222223333333444444455555"

    # Ledger has a PASS for old SHA and a pending entry for new SHA.
    ledger_rows = [
        {"pr": "3555", "head_sha": old_sha, "verdict": "PASS", "status": "success"},
        {"pr": "3555", "head_sha": new_sha, "status": "pending"},
    ]
    (ops / "peer_review_ledger.jsonl").write_text(
        "\n".join(json.dumps(r) for r in ledger_rows) + "\n",
        encoding="utf-8",
    )

    pr_ev = evaluate_pr_eligibility(_make_pr(3555, files=_five_files(), head_sha=new_sha))
    allowed, outcome, reason, _ = evaluate_peer_review_gate(pr_ev, tmp_path)
    assert allowed is False
    assert outcome == "HOLD"
    assert reason == "peer_review_pending"

    # If a PASS receipt matches the current SHA with no pending/fail, allow cleanly.
    (ops / "peer_review_ledger.jsonl").write_text(
        json.dumps({"pr": "3555", "head_sha": new_sha, "verdict": "PASS", "status": "success"}) + "\n",
        encoding="utf-8",
    )
    allowed2, outcome2, reason2, _ = evaluate_peer_review_gate(pr_ev, tmp_path)
    assert allowed2 is True
    assert outcome2 == "PASS"
    assert reason2 == "peer_review_passed"


def test_stale_pass_does_not_override_same_sha_fail_in_pr_comment(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    old_sha = "ccccccc111111122222223333333444444455555"
    new_sha = "ddddddd111111122222223333333444444455555"

    (ops / "peer_review_ledger.jsonl").write_text(
        json.dumps({"pr": "3555", "head_sha": old_sha, "verdict": "PASS", "status": "success"}) + "\n",
        encoding="utf-8",
    )
    pr = _make_pr(
        3555,
        files=_five_files(),
        head_sha=new_sha,
        comments=[{"body": "## Peer Review\n**Verdict — FAIL** (2 P1 bugs found)."}],
    )
    pr_ev = evaluate_pr_eligibility(pr)
    allowed, outcome, reason, payload = evaluate_peer_review_gate(pr_ev, tmp_path)
    assert allowed is False
    assert outcome == "FAIL"
    assert reason == "peer_review_failed"
    assert payload["fail_sources"] == ["pr_comment:0"]


def test_pr_review_changes_requested_blocks_merge(tmp_path: Path) -> None:
    pr = _make_pr(
        3558,
        files=_five_files(),
        reviews=[{"state": "CHANGES_REQUESTED", "body": "Please fix race condition."}],
    )
    pr_ev = evaluate_pr_eligibility(pr)
    allowed, outcome, reason, payload = evaluate_peer_review_gate(pr_ev, tmp_path)
    assert allowed is False
    assert outcome == "FAIL"
    assert reason == "peer_review_failed"
    assert payload["fail_sources"] == ["pr_review:0"]


def test_low_risk_under_five_files_with_no_receipt_is_allowed(tmp_path: Path) -> None:
    _configure_high_risk(tmp_path, ["hooks/**", "release/**"])
    pr = _make_pr(3560, files=["docs/readme.md", "src/helper.py"])
    pr_ev = evaluate_pr_eligibility(pr)

    allowed, outcome, reason, payload = evaluate_peer_review_gate(pr_ev, tmp_path)
    assert allowed is True
    assert outcome == "SKIP"
    assert reason == "peer_review_not_required_low_risk"
    assert payload["requires_check"] is False

    pipeline = MergeVerifyPipeline(tmp_path, enable_bon_mav=False, enable_phase4_gate=False)
    verdict = pipeline.verify(pr_ev)
    assert verdict.approved is True
    assert verdict.stages["peer_review_gate"]["passed"] is True


def test_skipped_trivial_diff_receipt_is_allowed(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    head_sha = "eeeeeee111111122222223333333444444455555"
    (ops / "peer_review_ledger.jsonl").write_text(
        json.dumps({"pr": "3561", "head_sha": head_sha, "status": "skipped_trivial_diff"}) + "\n",
        encoding="utf-8",
    )
    pr_ev = evaluate_pr_eligibility(_make_pr(3561, files=_five_files(), head_sha=head_sha))
    allowed, outcome, reason, _ = evaluate_peer_review_gate(pr_ev, tmp_path)
    assert allowed is True
    assert outcome == "PASS"
    assert reason == "peer_review_passed"


def test_corrupt_receipt_matching_pr_fails_closed(tmp_path: Path) -> None:
    receipts_dir = tmp_path / ".ops" / "peer_review_receipts"
    receipts_dir.mkdir(parents=True)
    (receipts_dir / "pr-3557.json").write_text("{not valid json!!!", encoding="utf-8")

    pr_ev = evaluate_pr_eligibility(_make_pr(3557, files=_five_files()))
    allowed, outcome, reason, payload = evaluate_peer_review_gate(pr_ev, tmp_path)
    assert allowed is False
    assert outcome == "HOLD"
    assert reason == "peer_review_corrupt_receipt"
    assert payload["corrupt_sources"] == ["pr-3557.json:invalid_json"]


def test_corrupt_ledger_line_matching_pr_fails_closed(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    (ops / "peer_review_ledger.jsonl").write_text(
        '{"pr": "3559", "verdict": "PASS"\n',
        encoding="utf-8",
    )

    pr_ev = evaluate_pr_eligibility(_make_pr(3559, files=_five_files()))
    allowed, outcome, reason, payload = evaluate_peer_review_gate(pr_ev, tmp_path)
    assert allowed is False
    assert outcome == "HOLD"
    assert reason == "peer_review_corrupt_receipt"
    assert payload["corrupt_sources"] == ["peer_review_ledger.jsonl:L1"]


def test_cached_pass_in_daemon_cannot_bypass_new_peer_review_fail(tmp_path: Path) -> None:
    head_sha = "fffffff111111122222223333333444444455555"
    pr = _make_pr(3562, files=_five_files(), head_sha=head_sha)
    commands_seen: list[list[str]] = []

    def fake_runner(cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
        cmd_list = list(cmd)
        commands_seen.append(cmd_list)
        if cmd_list[:3] == ["gh", "pr", "list"]:
            return _ok(json.dumps([pr]))
        return _ok()

    # Cycle 1: dry-run with no review receipt populates SHA cache with PASS.
    daemon_dry = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=True, runner=fake_runner, emit_comms=False)
    res1 = daemon_dry.run_once()
    assert res1.planned_prs == [3562]

    # Cycle 2: FAIL receipt arrives for the same SHA -> MUST block despite cache!
    receipts_dir = tmp_path / ".ops" / "peer_review_receipts"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    (receipts_dir / "pr-3562.json").write_text(
        json.dumps({"pr": 3562, "head_sha": head_sha, "verdict": "FAIL"}),
        encoding="utf-8",
    )
    res2 = daemon_dry.run_once()
    assert res2.planned_prs == []
    assert res2.skipped_prs[0]["reason"] == "peer_review_failed"
