"""Behavioral & live isolated-worktree E2E tests for Autonomous Nightly RSI Loop (#4494)."""

from __future__ import annotations

import json
import subprocess
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus import cli as fractalpus_cli
from fractalpus import commands as fractalpus_commands
from fractalpus import reopen_radar
from fractalpus.commands import cli_cells as fractalpus_cli_cells
from fractalpus.rsi_nightly import (
    FrictionSignal,
    RsiNightlyProposalV1,
    assert_not_main_branch,
    check_proposal_safety,
    check_target_path_safe,
    classify_pillar,
    compute_dedup_fingerprint,
    compute_roi_score,
    diagnose_and_propose,
    harvest_friction_signals,
    load_safety_policy,
    normalize_family_key,
    read_roi_ledger,
    run_nightly_rsi_loop,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _init_temp_git_repo(repo_dir: Path) -> str:
    """Create a real git repository on ``main`` with one clean initial commit."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "rsi-test@example.com"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "RSI Test"], cwd=str(repo_dir), check=True)
    (repo_dir / "README.md").write_text("# temp repo\n", encoding="utf-8")
    (repo_dir / ".gitignore").write_text(".ops/\n__pycache__/\n.pytest_cache/\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md", ".gitignore"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=str(repo_dir), check=True, capture_output=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    )
    return head.stdout.strip()


def _seed_friction_telemetry(repo_dir: Path) -> None:
    ops = repo_dir / ".ops"
    rsi_dir = ops / "rsi"
    ci_dir = ops / "ci"
    rsi_dir.mkdir(parents=True, exist_ok=True)
    ci_dir.mkdir(parents=True, exist_ok=True)

    events = [
        {
            "schema_version": "1.0",
            "event_id": "evt-healthy",
            "event": "heartbeat",
            "ts_utc": "2026-12-29T01:00:00Z",
            "source": "watchdog",
            "payload": {"status": "ok"},
        },
        {
            "schema_version": "1.0",
            "event_id": "evt-spec-1",
            "event": "guard_violation",
            "ts_utc": "2026-12-29T02:00:00Z",
            "source": "hook",
            "payload": {
                "mast_tag": "MAST-SPEC",
                "family_hint": "topology_schema_drift",
                "summary": "Topology schema violation on run-101 abc1234",
                "severity": "high",
            },
        },
        {
            "schema_version": "1.0",
            "event_id": "evt-spec-2",
            "event": "guard_violation",
            "ts_utc": "2026-12-29T03:00:00Z",
            "source": "hook",
            "payload": {
                "mast_tag": "MAST-SPEC",
                "family_hint": "topology_schema_drift",
                "summary": "Topology schema violation on run-202 def5678",
                "severity": "critical",
            },
        },
        {
            "schema_version": "1.0",
            "event_id": "evt-align-1",
            "event": "prompt_alignment_drift",
            "ts_utc": "2026-12-29T04:00:00Z",
            "source": "eval",
            "payload": {
                "mast_tag": "MAST-ALIGN",
                "family_hint": "rubric_proxy_substitution",
                "summary": "Rubric semantic proxy substitution detected",
                "severity": "medium",
            },
        },
    ]
    (rsi_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n",
        encoding="utf-8",
    )

    (ci_dir / "pytest_nightly.log").write_text(
        "collecting ... collected 5 items\n"
        "FAILED tests/test_widget.py::test_timeout - TimeoutError: hung\n"
        "exit code 1\n",
        encoding="utf-8",
    )
    (ci_dir / "ci_receipt.json").write_text(
        json.dumps(
            {
                "status": "failed",
                "exit_code": 1,
                "family_hint": "ci_pytest_timeout",
                "summary": "CI pytest timeout on nightly runner",
                "ts_utc": "2026-12-29T05:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    store_path = ops / "reopen_radar.jsonl"
    reopen_radar.register(
        repo_dir,
        store_path=store_path,
        hypothesis_id="hyp_flaky_cache",
        title="Cache invalidation regression",
        description="Reopened after stale hit regression",
        reason_deferred="Needs deterministic regression test",
        proposed_wave_action="Add regression gate for stale cache keys",
    )
    reopen_radar.reopen(
        repo_dir,
        store_path=store_path,
        hypothesis_id="hyp_flaky_cache",
        reason="Stale cache regression recurred twice in CI",
    )


def test_harvest_friction_signals_all_sources_and_offline_fail_open(tmp_path: Path) -> None:
    _seed_friction_telemetry(tmp_path)

    def _fake_gh_ok(cmd: list[str], **_kwargs: object) -> types.SimpleNamespace:
        assert cmd[:4] == ["gh", "run", "list", "--status"]
        return types.SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                [
                    {
                        "databaseId": 9901,
                        "workflowName": "CI",
                        "displayTitle": "Nightly regression suite",
                        "headBranch": "main",
                        "createdAt": "2026-12-29T06:00:00Z",
                        "url": "https://github.com/org/repo/actions/runs/9901",
                        "conclusion": "failure",
                    }
                ]
            ),
            stderr="",
        )

    signals, receipts = harvest_friction_signals(
        tmp_path,
        include_gh_ci=True,
        gh_runner=_fake_gh_ok,
    )
    sources = {s.source for s in signals}
    assert "rsi_events" in sources
    assert "ci_failure_local" in sources
    assert "reopen_radar" in sources
    assert "ci_failure_gh" in sources
    # Healthy heartbeat event must be filtered out.
    assert not any("heartbeat" in s.family_hint for s in signals)
    assert any(r["source"] == "reopen_radar" and r["used_organ"] is True for r in receipts)

    # Verify offline/error gh_runner fails open without raising.
    def _fake_gh_fail(cmd: list[str], **_kwargs: object) -> types.SimpleNamespace:
        return types.SimpleNamespace(returncode=1, stdout="", stderr="offline")

    sigs_off, recs_off = harvest_friction_signals(
        tmp_path,
        include_gh_ci=True,
        gh_runner=_fake_gh_fail,
    )
    assert len(sigs_off) >= 4
    gh_rec = next(r for r in recs_off if r["source"] == "ci_failure_gh")
    assert gh_rec["ok"] is False


def test_cluster_three_pillar_classification_roi_and_dedup(tmp_path: Path) -> None:
    s_prog_1 = FrictionSignal(
        source="rsi_events",
        mast_tag="MAST-SPEC",
        family_hint="topology_guard_run-12",
        receipt_path=".ops/rsi/events.jsonl#L1",
        summary="Topology schema guard violation",
        timestamp="2026-12-29T01:00:00Z",
        severity="high",
    )
    s_prog_2 = FrictionSignal(
        source="ops_receipt",
        mast_tag="MAST-SPEC",
        family_hint="topology_guard_run-99",
        receipt_path=".ops/receipts/r1.json",
        summary="Topology schema guard violation again",
        timestamp="2026-12-29T02:00:00Z",
        severity="critical",
    )
    s_intel = FrictionSignal(
        source="rsi_events",
        mast_tag="MAST-ALIGN",
        family_hint="rubric_proxy_drift",
        receipt_path=".ops/rsi/events.jsonl#L2",
        summary="Prompt rubric semantic proxy substitution",
        timestamp="2026-12-29T03:00:00Z",
        severity="medium",
    )
    s_reg = FrictionSignal(
        source="reopen_radar",
        mast_tag="MAST-VERIFY",
        family_hint="reopen_radar:stale_cache",
        receipt_path=".ops/reopen_radar.jsonl",
        summary="Assertion failure on cache hit",
        timestamp="2026-12-29T04:00:00Z",
        severity="high",
    )

    assert normalize_family_key(s_prog_1) == normalize_family_key(s_prog_2)
    assert classify_pillar("mast_spec:topology_guard", [s_prog_1]) == "program_gate"
    assert classify_pillar("mast_align:rubric_proxy_drift", [s_intel]) == "intelligence_pack"
    assert classify_pillar("reopen_radar:stale_cache", [s_reg]) == "regression_test"

    base_score = compute_roi_score([s_reg], "regression_test", prior_recurrence=0)
    recur_score = compute_roi_score([s_reg], "regression_test", prior_recurrence=3)
    assert recur_score > base_score

    reg_fp = compute_dedup_fingerprint(normalize_family_key(s_reg), "regression_test")
    now = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)
    proposals, clustered, _recs = diagnose_and_propose(
        [s_prog_1, s_prog_2, s_intel, s_reg],
        repo_root=tmp_path,
        open_items=[
            {
                "kind": "pr",
                "number": 500,
                "title": f"[Nightly RSI] Prevent stale cache [{reg_fp}]",
                "headRefName": "rsi-nightly/stale-cache",
                "url": "https://github.com/org/repo/pull/500",
            }
        ],
        expiry_days=30,
        now=now,
    )
    assert clustered == 3
    by_pillar = {p.pillar_class: p for p in proposals}
    assert set(by_pillar.keys()) == {"program_gate", "intelligence_pack", "regression_test"}
    assert by_pillar["program_gate"].signal_count == 2
    assert by_pillar["regression_test"].status == "deduplicated"
    assert by_pillar["program_gate"].status == "proposed"
    # Reason + Expiry mandatory metadata on every proposal.
    for prop in proposals:
        assert prop.schema_version == "RsiNightlyProposalV1"
        assert prop.reason
        assert prop.expiry_iso.startswith("2027-01-28T")
        assert prop.roi_score > 0


def test_safety_rails_block_forbidden_paths_and_main_branch(tmp_path: Path) -> None:
    policy = load_safety_policy(tmp_path, max_live_prs=1, cooldown_hours=24.0)
    for bad_path in (
        ".env",
        ".env.local",
        ".git/config",
        "pyproject.toml",
        "hooks/guard_universal_safety.py",
        ".github/workflows/ci.yml",
        "../outside.py",
        "/etc/passwd",
        "keys/server.pem",
        "config/credentials.json",
        "AGENTS.md",
    ):
        ok, _reason = check_target_path_safe(bad_path, policy)
        assert ok is False, f"expected blocked path: {bad_path}"

    ok_good, _ = check_target_path_safe("tests/test_rsi_regression_sample.py", policy)
    assert ok_good is True

    bad_prop = RsiNightlyProposalV1(
        proposal_id="rsi-bad",
        family_key="bad_family",
        title="Unsafe proposal",
        pillar_class="program_gate",
        reason="Test reason",
        expiry_iso="2027-02-01T00:00:00Z",
        target_paths=["pyproject.toml"],
    )
    prop_ok, prop_reason = check_proposal_safety(bad_prop, policy)
    assert prop_ok is False
    assert "forbidden" in prop_reason or "immutable" in prop_reason

    for protected in ("main", "master", "HEAD", ""):
        with pytest.raises(RuntimeError):
            assert_not_main_branch(protected)


def test_live_isolated_worktree_e2e_and_cooldown_rate_limits(tmp_path: Path) -> None:
    initial_sha = _init_temp_git_repo(tmp_path)
    _seed_friction_telemetry(tmp_path)

    # First live pass: rate limit = 2, no GitHub PR mutations.
    t0 = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)
    res1 = run_nightly_rsi_loop(
        tmp_path,
        live=True,
        open_pr=False,
        max_live_prs=2,
        cooldown_hours=24.0,
        fetch_gh_open=False,
        now=t0,
    )
    assert res1.ok is True
    assert res1.mode == "live"
    assert res1.harvested_count >= 4
    assert res1.clustered_families >= 3
    assert len(res1.live_executions) == 2

    for exc in res1.live_executions:
        assert exc["status"] == "verified_live", f"execution failed: {exc}"
        assert exc["worktree_cleaned"] is True
        assert exc["verification"]["passed"] is True
        assert exc["verification"]["pytest_rc"] == 0
        assert exc["verification"]["ruff_rc"] in (None, 0)

    # Rate limit blocked remaining eligible proposals.
    assert any(p.status == "blocked_rate_limit" for p in res1.proposals)
    assert any("rate_limit_reached" in b["reason"] for b in res1.safety_blocks)

    # Main branch and working tree remain completely untouched.
    head_after = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(tmp_path),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert head_after == initial_sha
    status_out = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(tmp_path),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert status_out == ""

    # Temporary worktrees must be fully cleaned up.
    wt_list = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=str(tmp_path),
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert wt_list.count("worktree ") == 1

    # ROI ledger recorded both live verified executions.
    ledger = read_roi_ledger(Path(res1.roi_ledger_path))
    assert len(ledger) == 2
    assert {entry["status"] for entry in ledger} == {"verified_live"}
    assert all(entry["schema_version"] == "RsiNightlyRoiV1" for entry in ledger)

    # Second run 1 hour later must block the 2 executed families via cooldown.
    res2 = run_nightly_rsi_loop(
        tmp_path,
        live=False,
        max_live_prs=2,
        cooldown_hours=24.0,
        fetch_gh_open=False,
        now=t0 + timedelta(hours=1),
    )
    cooldown_blocks = [b for b in res2.safety_blocks if "cooldown_active" in b["reason"]]
    assert len(cooldown_blocks) == 2
    assert sum(1 for p in res2.proposals if p.status == "blocked_cooldown") == 2


def test_cli_dry_run_json_in_process_and_subprocess(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _init_temp_git_repo(tmp_path)
    _seed_friction_telemetry(tmp_path)

    # In-process invocation of live entrypoint fractalpus.cli:main.
    rc = fractalpus_cli.main(
        ["rsi-loop", "--dry-run", "--json", "--repo-root", str(tmp_path)]
    )
    assert rc == 0
    captured = capsys.readouterr().out
    payload = json.loads(captured)
    assert payload["ok"] is True
    assert payload["mode"] == "dry-run"
    assert payload["harvested_count"] >= 4
    assert payload["clustered_families"] >= 3
    assert payload["live_executions"] == []
    assert payload["proposals"]
    assert all(p["schema_version"] == "RsiNightlyProposalV1" for p in payload["proposals"])
    assert not Path(payload["roi_ledger_path"]).exists()

    # Verify drop-in CLI cell registration and passthrough via fractalpus.commands.cli_cells.
    assert fractalpus_commands.dispatch_passthrough("rsi-loop", ["--dry-run"]) is None
    pt_rc = fractalpus_cli_cells.dispatch_cli_cells_passthrough(
        ["rsi-loop", "--dry-run", "--json", "--repo-root", str(tmp_path)]
    )
    assert pt_rc == 0
    pt_payload = json.loads(capsys.readouterr().out)
    assert pt_payload["ok"] is True
    assert pt_payload["mode"] == "dry-run"
    assert len(pt_payload["proposals"]) == len(payload["proposals"])

    # Subprocess invocation against this repository checkout.
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.cli",
            "rsi-loop",
            "--dry-run",
            "--json",
            "--repo-root",
            str(tmp_path),
        ],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    sub_payload = json.loads(proc.stdout)
    assert sub_payload["ok"] is True
    assert sub_payload["mode"] == "dry-run"
    assert len(sub_payload["proposals"]) == len(payload["proposals"])
