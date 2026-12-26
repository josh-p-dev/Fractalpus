"""Tests for R47.6 Sharded CoS Pool, dynamic scaling, routing, SmartScripts, and CLI E2E."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

WORKTREE_ROOT = Path(__file__).resolve().parents[1]


class _FakeClock:
    """Deterministic controllable clock for lease TTL expiry tests."""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class _StubGovernor:
    """Stubbed DynamicResourceGovernor for unbounded scaling and backpressure tests."""

    def __init__(
        self,
        *,
        free_ram_gb: float = 256.0,
        min_ram_headroom_gb: float = 4.0,
        cpu_percent: float = 12.0,
        cpu_pause_threshold: float = 90.0,
        recommended_delta: int = 500,
        can_spawn: bool = True,
        retry_after_sec: float = 0.0,
        reason: str = "healthy",
    ) -> None:
        self.free_ram_gb = free_ram_gb
        self.min_ram_headroom_gb = min_ram_headroom_gb
        self.cpu_percent = cpu_percent
        self.cpu_pause_threshold = cpu_pause_threshold
        self.recommended_delta = recommended_delta
        self.can_spawn = can_spawn
        self.retry_after_sec = retry_after_sec
        self.reason = reason

    def evaluate(self) -> dict[str, Any]:
        return {
            "free_ram_gb": self.free_ram_gb,
            "min_ram_headroom_gb": self.min_ram_headroom_gb,
            "cpu_percent": self.cpu_percent,
            "cpu_pause_threshold": self.cpu_pause_threshold,
            "recommended_delta": self.recommended_delta,
            "can_spawn": self.can_spawn,
            "retry_after_sec": self.retry_after_sec,
            "reason": self.reason,
        }


class _StubVerifyPipeline:
    """Stubbed MergeVerifyPipeline returning a clean approved verdict."""

    def __init__(self, *, approved: bool = True, reason: str = "verified_clean") -> None:
        self.approved = approved
        self.reason = reason
        self.calls: list[dict[str, Any]] = []

    def verify(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"method": "verify", "args": args, "kwargs": kwargs})
        return {
            "approved": self.approved,
            "ok": self.approved,
            "reason": self.reason,
            "checks": ["ci_green", "clean_mergeable"],
        }

    def run(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.verify(*args, **kwargs)

    def evaluate(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.verify(*args, **kwargs)

    def __call__(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.verify(*args, **kwargs)


def _run_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": str(WORKTREE_ROOT)}
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus", "ship-sharded", *args],
        cwd=str(WORKTREE_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _parse_json_stdout(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    raw = proc.stdout.strip()
    assert raw, f"Expected JSON stdout, got empty stdout (stderr={proc.stderr!r})"
    return json.loads(raw)


# ---------------------------------------------------------------------------
# 1. Dynamic scaling proof + backpressure tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("open_prs", "expected_demand"),
    [
        (50, 25),
        (100, 50),
        (200, 100),
    ],
)
def test_dynamic_scaling_unbounded_with_ample_headroom(
    tmp_path: Path,
    open_prs: int,
    expected_demand: int,
) -> None:
    from fractalpus.autopilot.cos_shard_pool import CosShardPool
    from fractalpus.autopilot.pr_lease_registry import PRLeaseRegistry

    ops_dir = tmp_path / "ops"
    leases_dir = tmp_path / "leases"
    gov = _StubGovernor(
        free_ram_gb=512.0,
        cpu_percent=10.0,
        recommended_delta=1000,
        can_spawn=True,
        retry_after_sec=0.0,
        reason="ample_headroom",
    )
    pool = CosShardPool(
        repo_root=WORKTREE_ROOT,
        ops_dir=ops_dir,
        leases_dir=leases_dir,
        lease_registry=PRLeaseRegistry(leases_dir=leases_dir),
        governor=gov,
        prs_per_shard_target=2.0,
    )
    # Register @cos-1 and @cos-3 so next_shard_ids must skip 1 and 3
    pool.register_shard("@cos-1", "cid-cos-1", ops_dir=ops_dir)
    pool.register_shard("@cos-3", "cid-cos-3", ops_dir=ops_dir)

    plan = pool.plan_scaling(open_prs=open_prs)
    plan_dict = plan.to_dict() if hasattr(plan, "to_dict") else dict(plan)

    assert plan_dict["queue_demand"] == expected_demand
    assert plan_dict["spawn_delta"] == expected_demand - 2
    assert plan_dict["backpressure_active"] is False

    next_ids = list(plan_dict["next_shard_ids"])
    assert len(next_ids) == expected_demand - 2
    assert "@cos-1" not in next_ids
    assert "@cos-3" not in next_ids
    assert next_ids[0] == "@cos-2"
    assert next_ids[1] == "@cos-4"


@pytest.mark.parametrize(
    ("gov_kwargs", "expected_reason"),
    [
        (
            {
                "free_ram_gb": 64.0,
                "cpu_percent": 15.0,
                "recommended_delta": 0,
                "can_spawn": False,
                "retry_after_sec": 42.0,
                "reason": "http_429_retry_after",
            },
            "http_429_retry_after",
        ),
        (
            {
                "free_ram_gb": 1.5,
                "min_ram_headroom_gb": 4.0,
                "cpu_percent": 15.0,
                "recommended_delta": 0,
                "can_spawn": False,
                "retry_after_sec": 0.0,
                "reason": "low_ram_headroom",
            },
            "low_ram_headroom",
        ),
        (
            {
                "free_ram_gb": 64.0,
                "cpu_percent": 95.0,
                "cpu_pause_threshold": 90.0,
                "recommended_delta": 0,
                "can_spawn": False,
                "retry_after_sec": 0.0,
                "reason": "high_cpu_load",
            },
            "high_cpu_load",
        ),
    ],
)
def test_dynamic_scaling_backpressure_halts_spawning(
    tmp_path: Path,
    gov_kwargs: dict[str, Any],
    expected_reason: str,
) -> None:
    from fractalpus.autopilot.cos_shard_pool import CosShardPool
    from fractalpus.autopilot.pr_lease_registry import PRLeaseRegistry

    gov = _StubGovernor(**gov_kwargs)
    pool = CosShardPool(
        repo_root=WORKTREE_ROOT,
        ops_dir=tmp_path / "ops",
        leases_dir=tmp_path / "leases",
        lease_registry=PRLeaseRegistry(leases_dir=tmp_path / "leases"),
        governor=gov,
        prs_per_shard_target=2.0,
    )

    plan = pool.plan_scaling(open_prs=100)
    plan_dict = plan.to_dict() if hasattr(plan, "to_dict") else dict(plan)

    assert plan_dict["spawn_delta"] == 0
    assert plan_dict["backpressure_active"] is True
    reason = str(plan_dict.get("reason") or plan_dict.get("backpressure_reason") or "")
    assert reason == expected_reason


# ---------------------------------------------------------------------------
# 2. Anti-sandbag auditor test
# ---------------------------------------------------------------------------


def test_anti_sandbag_auditor_zero_findings_on_sharded_cos_modules() -> None:
    from fractalpus.anti_sandbag_auditor import (
        detect_invented_parallel_caps,
        scan_python_for_hard_cap_slop,
    )

    candidate_paths = [
        WORKTREE_ROOT / "fractalpus" / "autopilot" / "pr_lease_registry.py",
        WORKTREE_ROOT / "fractalpus" / "autopilot" / "cos_shard_pool.py",
        WORKTREE_ROOT / "fractalpus" / "commands" / "ship_sharded_cell.py",
    ]
    existing_paths = [p for p in candidate_paths if p.is_file()]
    assert (WORKTREE_ROOT / "fractalpus" / "autopilot" / "cos_shard_pool.py") in existing_paths
    assert (WORKTREE_ROOT / "fractalpus" / "commands" / "ship_sharded_cell.py") in existing_paths

    cap_findings = detect_invented_parallel_caps(WORKTREE_ROOT, target_paths=existing_paths)
    slop_findings = scan_python_for_hard_cap_slop(WORKTREE_ROOT, target_paths=existing_paths)

    assert cap_findings == [], f"Unexpected invented parallel cap findings: {cap_findings}"
    assert slop_findings == [], f"Unexpected hard-cap slop findings: {slop_findings}"


# ---------------------------------------------------------------------------
# 3. Sharded #pr-ready routing + TTL reclaim & reroute
# ---------------------------------------------------------------------------


def test_sharded_pr_ready_routing_balanced_no_double_assign_and_ttl_reroute(
    tmp_path: Path,
) -> None:
    from fractalpus.autopilot.cos_shard_pool import CosShardPool
    from fractalpus.autopilot.pr_lease_registry import PRLeaseRegistry

    clock = _FakeClock()
    ops_dir = tmp_path / "ops"
    leases_dir = tmp_path / "leases"
    registry = PRLeaseRegistry(leases_dir=leases_dir, default_ttl_sec=60.0, clock=clock)
    pool = CosShardPool(
        repo_root=WORKTREE_ROOT,
        ops_dir=ops_dir,
        leases_dir=leases_dir,
        lease_registry=registry,
        governor=_StubGovernor(),
    )

    for idx in (1, 2, 3):
        pool.register_shard(f"@cos-{idx}", f"cid-cos-{idx}", ops_dir=ops_dir)

    dispatched: list[dict[str, Any]] = []

    def _fake_transport(*args: Any, **kwargs: Any) -> dict[str, Any]:
        dispatched.append({"args": args, "kwargs": kwargs})
        return {"ok": True, "delivered": True}

    pr_batch = [101, 102, 103, 104, 105, 106, 101, 102]  # includes duplicates
    unique_prs = set(pr_batch)
    result = pool.route_pr_ready(pr_batch, ttl_sec=60.0, transport=_fake_transport, dry_run=False)

    assert result["woke_l0"] is False
    decisions = result.get("decisions") or result.get("routed") or []
    assigned = [
        d for d in decisions
        if (d.get("status") if isinstance(d, dict) else getattr(d, "status", "")) in {"routed", "assigned", "leased"}
    ]
    assert len(assigned) == len(unique_prs)

    counts: dict[str, int] = {"@cos-1": 0, "@cos-2": 0, "@cos-3": 0}
    seen_prs: set[int] = set()
    for item in assigned:
        pr_num = item["pr_number"] if isinstance(item, dict) else item.pr_number
        shard = item["shard_id"] if isinstance(item, dict) else item.shard_id
        assert pr_num not in seen_prs, f"Double-assigned PR {pr_num}"
        seen_prs.add(pr_num)
        counts[shard] = counts.get(shard, 0) + 1

    assert counts == {"@cos-1": 2, "@cos-2": 2, "@cos-3": 2}

    # Re-routing the same active PRs must NOT double-assign
    second = pool.route_pr_ready([101, 102], ttl_sec=60.0, transport=_fake_transport, dry_run=False)
    assert second["woke_l0"] is False
    second_decisions = second.get("decisions") or second.get("routed") or []
    for item in second_decisions:
        status = item["status"] if isinstance(item, dict) else item.status
        assert status == "already_leased"

    # Advance clock past TTL expiry and verify reclaim_and_reroute_expired
    clock.advance(120.0)
    reroute = pool.reclaim_and_reroute_expired(ttl_sec=60.0, transport=_fake_transport, dry_run=False)
    assert reroute.get("woke_l0", False) is False
    assert (reroute.get("reroute") or {}).get("woke_l0", False) is False
    reaped_prs = reroute.get("reaped_prs") or reroute.get("reclaimed") or []
    assert len(reaped_prs) == len(unique_prs)
    active_after = registry.list_leases(include_expired=False)
    assert len(active_after) == len(unique_prs)


# ---------------------------------------------------------------------------
# 4. Paired MergeVerifyPipeline + $0 SmartScript receipt & approved merge lock
# ---------------------------------------------------------------------------


def test_route_verify_merge_uses_dispatched_lease(tmp_path: Path) -> None:
    from fractalpus.autopilot.cos_shard_pool import CosShardPool
    from fractalpus.autopilot.merge_train_v2 import MergeVerifyPipeline

    pool = CosShardPool(repo_root=tmp_path)
    pool.register_shard("@cos-1", "cid-cos-1")
    routed = pool.route_pr_ready([101], transport=lambda *_: {"ok": True})
    decision, = routed["decisions"]
    token = decision["lease_token"]
    assert decision["status"] == "routed" and token
    (tmp_path / "foo.py").write_text("x = 2\n", encoding="utf-8")
    diff = "diff --git a/foo.py b/foo.py\n--- a/foo.py\n+++ b/foo.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    pipeline = MergeVerifyPipeline(tmp_path, diff_provider=lambda _: diff)
    calls = []

    def run(cmd, **kwargs):
        assert pool.lease_registry.inspect_lease(101).lease_token == token
        calls.append(cmd)
        return {"returncode": 0}

    receipt = pool.run_shard_precheck_and_ops(
        {"pr_number": 101, "files": ["foo.py"]}, decision["shard_id"],
        lease_token=token, verify_pipeline=pipeline, smartscripts=("ci-unblock",),
        dry_run=False, llm_approval=True, merge_runner=run,
    )
    assert receipt.ok and receipt.merged and receipt.lease_token == token
    assert receipt.merge_verify_approved and receipt.smartscripts["ci-unblock"]["success"]
    assert receipt.merge_lock["acquired"]
    assert [cmd[:2] for cmd in calls] == [["gh", "pr"], ["git", "pull"]]
    assert calls[0][2:4] == ["merge", "101"]
    assert receipt.lease_released and pool.lease_registry.inspect_lease(101) is None


@pytest.mark.parametrize("replace", [False, True])
def test_expiry_during_verification_blocks_merge(tmp_path: Path, replace: bool) -> None:
    from fractalpus.autopilot.cos_shard_pool import CosShardPool
    from fractalpus.autopilot.pr_lease_registry import PRLeaseRegistry

    clock = _FakeClock()
    registry = PRLeaseRegistry(leases_dir=tmp_path / "leases", clock=clock)
    pool = CosShardPool(repo_root=tmp_path, lease_registry=registry)
    successors = []

    def verify(pr):
        clock.advance(31)
        if replace:
            successors.append(registry.claim_pr(pr.pr_number, "@cos-1").lease_token)
        return {"approved": True}

    receipt = pool.run_shard_precheck_and_ops(
        101, "@cos-1", ttl_sec=30, smartscripts=(), dry_run=False, llm_approval=True,
        verify_pipeline=SimpleNamespace(verify=verify),
        merge_runner=lambda *a, **kw: pytest.fail("stale worker ran a merge command"),
    )
    assert not receipt.ok and not receipt.merged
    assert receipt.merge_lock["acquired"]
    if replace:
        assert registry.inspect_lease(101).lease_token == successors[0] != receipt.lease_token


@pytest.mark.parametrize("failure", ["verify", "unsuccessful", "exception", "missing_status"])
def test_failed_prechecks_stop_scripts_and_merge(tmp_path: Path, monkeypatch, failure: str) -> None:
    from fractalpus.autopilot import cos_shard_pool as shards

    calls = []

    def script(skill, *args, **kwargs):
        calls.append(skill)
        if failure == "exception":
            raise RuntimeError("script failed")
        return {} if failure == "missing_status" else {"success": False}

    monkeypatch.setattr(shards, "run_fleet_script", script)
    pool = shards.CosShardPool(repo_root=tmp_path)
    receipt = pool.run_shard_precheck_and_ops(
        101, "@cos-1", dry_run=False, llm_approval=True,
        verify_pipeline=_StubVerifyPipeline(approved=failure != "verify", reason="blocked"),
        smartscripts=("ci-unblock", "merge-closeout"),
        merge_runner=lambda *a, **kw: pytest.fail("failed gate reached merge"),
    )
    assert calls == ([] if failure == "verify" else ["ci-unblock"])
    assert not receipt.ok and not receipt.merged and receipt.lease_released
    assert receipt.merge_lock is None


def test_waiting_for_merge_guard_consumes_routed_ttl(tmp_path: Path, monkeypatch) -> None:
    from fractalpus.autopilot.cos_shard_pool import CosShardPool
    from fractalpus.autopilot.pr_lease_registry import PRLeaseRegistry

    clock = _FakeClock()
    registry = PRLeaseRegistry(tmp_path / "leases", clock=clock)
    pool = CosShardPool(repo_root=tmp_path, lease_registry=registry)
    pool.register_shard("@cos-1", "cid-cos-1")
    routed = pool.route_pr_ready([101], ttl_sec=30, transport=lambda *_: {"ok": True})
    guard = registry.main_merge_lock

    @contextmanager
    def delayed_guard(*args, **kwargs):
        clock.advance(31)
        with guard(*args, **kwargs) as lock:
            yield lock

    monkeypatch.setattr(registry, "main_merge_lock", delayed_guard)
    receipt = pool.run_shard_precheck_and_ops(
        101, "@cos-1", lease_token=routed["decisions"][0]["lease_token"],
        dry_run=False, llm_approval=True, smartscripts=(), verify_pipeline=_StubVerifyPipeline(),
        merge_runner=lambda *a, **kw: pytest.fail("lease expired in merge queue"),
    )
    assert receipt.merge_lock["acquired"] and receipt.reason == "lease_expired"
    assert not receipt.ok and not receipt.merged


def test_paired_merge_verify_and_smartscripts_pending_review_and_approved_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus.autopilot.cos_shard_pool import CosShardPool
    from fractalpus.autopilot.pr_lease_registry import PRLeaseRegistry

    leases_dir = tmp_path / "leases"
    ops_dir = tmp_path / "ops"
    store_dir = tmp_path / "smartscripts_store"
    registry = PRLeaseRegistry(leases_dir=leases_dir, default_ttl_sec=120.0)
    pool = CosShardPool(
        repo_root=WORKTREE_ROOT,
        ops_dir=ops_dir,
        leases_dir=leases_dir,
        lease_registry=registry,
        governor=_StubGovernor(),
        smartscripts_store_dir=store_dir,
    )

    stub_verify = _StubVerifyPipeline(approved=True)
    receipt = pool.run_shard_precheck_and_ops(
        8001,
        "@cos-1",
        run_merge_verify=True,
        smartscripts=("merge-closeout", "retire-and-prune", "ci-unblock"),
        dry_run=True,
        llm_approval=None,
        verify_pipeline=stub_verify,
        repo_root=WORKTREE_ROOT,
        smartscripts_store_dir=store_dir,
    )
    receipt_dict = receipt.to_dict() if hasattr(receipt, "to_dict") else dict(receipt)

    assert receipt_dict["requires_llm_judgment"] is True
    assert receipt_dict["llm_judgment_status"] == "pending_review"
    assert receipt.ok and all(s["success"] for s in receipt.smartscripts.values())
    assert len(stub_verify.calls) >= 1
    # Lease must be released in finally when keep_lease_for_review=False
    assert registry.inspect_lease(8001) is None

    # Approved non-dry-run path must acquire main_merge_lock and invoke merge_runner
    merge_calls: list[Any] = []
    fleet_calls = []
    done = tmp_path / "DONE.json"
    done.write_text('{"status": "done"}', encoding="utf-8")

    def run_external(cmd: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        fleet_calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"headRefOid": "abc123", "statusCheckRollup": []}), ""
            )
        if cmd == [
            sys.executable, "-m", "fractalpus", "bus", "retire", "--conversation-id",
            "lane-1", "--archive", "--no-recursive", "--no-reap-orphans",
        ]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        pytest.fail(f"unexpected unguarded Fleet command: {cmd}")

    monkeypatch.setattr(subprocess, "run", run_external)

    def _stub_merge_runner(*args: Any, **kwargs: Any) -> Any:
        merge_calls.append({"args": args, "kwargs": kwargs})
        return SimpleNamespace(returncode=0, stdout="merged\n", stderr="")

    approved_receipt = pool.run_shard_precheck_and_ops(
        8002,
        "@cos-2",
        lane_id="lane-1",
        done_json_path=done,
        run_merge_verify=True,
        smartscripts=("merge-closeout", "retire-and-prune", "ci-unblock"),
        dry_run=False,
        llm_approval={"approved": True},
        verify_pipeline=_StubVerifyPipeline(approved=True),
        merge_runner=_stub_merge_runner,
        repo_root=WORKTREE_ROOT,
        smartscripts_store_dir=store_dir,
    )
    approved_dict = approved_receipt.to_dict() if hasattr(approved_receipt, "to_dict") else dict(approved_receipt)

    lock_receipt = approved_dict.get("main_merge_lock_receipt") or approved_dict.get("merge_lock")
    assert isinstance(lock_receipt, dict)
    assert lock_receipt["acquired"] is True
    assert approved_receipt.ok and approved_receipt.merged
    assert len(merge_calls) == 2 and len(fleet_calls) == 2
    assert merge_calls[0]["args"][0][-2:] == ["--match-head-commit", "abc123"]
    assert registry.inspect_lease(8002) is None


def test_required_retirement_rejects_missing_done_evidence(tmp_path: Path) -> None:
    from fractalpus.autopilot.cos_shard_pool import CosShardPool

    receipt = CosShardPool(repo_root=tmp_path).run_shard_precheck_and_ops(
        101, "@cos-1", dry_run=False, llm_approval=True,
        verify_pipeline=_StubVerifyPipeline(), smartscripts=("retire-and-prune",),
        merge_runner=lambda *a, **kw: pytest.fail("missing DONE evidence reached merge"),
    )
    assert not receipt.ok and receipt.reason == "smartscript_failed:retire-and-prune"
    assert receipt.smartscripts["retire-and-prune"]["success"] is False
    assert receipt.lease_released


# ---------------------------------------------------------------------------
# 5. Real CLI subprocess E2E
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("handoff", ["--token", "--route-id"])
def test_cli_routed_verify_rejects_replay(tmp_path: Path, monkeypatch, capsys, handoff: str) -> None:
    from fractalpus.autopilot import cos_shard_pool as shards
    from fractalpus.commands.ship_sharded_cell import register_ship_sharded_parser

    pool = shards.CosShardPool(repo_root=tmp_path)
    pool.register_shard("@cos-1", "cid-cos-1")
    messages = []

    def deliver(cid, text, envelope):
        messages.append(envelope.payload)
        return {"ok": True}

    routed = pool.route_pr_ready([101], transport=deliver)
    token = routed["decisions"][0]["lease_token"]
    message, = messages
    assert token and token not in json.dumps(message)
    value = token if handoff == "--token" else message["route_id"]
    pipeline = _StubVerifyPipeline()
    monkeypatch.setattr(shards, "MergeVerifyPipeline", lambda repo: pipeline)
    parser = argparse.ArgumentParser()
    register_ship_sharded_parser(parser.add_subparsers())
    args = parser.parse_args([
        "ship-sharded", "verify", "--repo", str(tmp_path), "--pr", "101", "--shard", "@cos-1",
        handoff, value, "--smartscripts", "ci-unblock", "--json",
    ])
    assert args.func(args) == 0
    verified = json.loads(capsys.readouterr().out)
    assert verified["lease_token"] == token and verified["lease_released"]
    successor = pool.lease_registry.claim_pr(101, "@cos-1")
    assert successor.acquired
    assert args.func(args) == 1
    assert not json.loads(capsys.readouterr().out)["lease_acquired"]
    assert len(pipeline.calls) == 1
    assert pool.lease_registry.inspect_lease(101) == successor.lease


def test_cli_ship_sharded_e2e_subprocess(tmp_path: Path) -> None:
    leases_dir = tmp_path / "leases"
    leases_str = str(leases_dir)

    # 1. status --json (exit 0)
    status_proc = _run_cli(["status", "--leases-dir", leases_str, "--json"])
    assert status_proc.returncode == 0, status_proc.stderr
    status_data = _parse_json_stdout(status_proc)
    assert isinstance(status_data, dict)

    # 2. claim --pr 9001 --shard @cos-1 (exit 0)
    claim_proc = _run_cli(
        ["claim", "--pr", "9001", "--shard", "@cos-1", "--leases-dir", leases_str, "--json"]
    )
    assert claim_proc.returncode == 0, claim_proc.stderr
    claim_data = _parse_json_stdout(claim_proc)
    assert claim_data.get("acquired") is True
    token = claim_data.get("lease_token") or (claim_data.get("lease") or {}).get("lease_token")
    assert token, f"Expected lease_token in claim output: {claim_data}"

    # 2b. duplicate claim by @cos-2 (exit 1)
    dup_proc = _run_cli(
        ["claim", "--pr", "9001", "--shard", "@cos-2", "--leases-dir", leases_str, "--json"]
    )
    assert dup_proc.returncode == 1, f"Expected exit 1 on duplicate claim, got {dup_proc.returncode}"

    # 3. renew --pr 9001 --shard @cos-1 --token <tok> (exit 0)
    renew_proc = _run_cli(
        [
            "renew",
            "--pr",
            "9001",
            "--shard",
            "@cos-1",
            "--token",
            str(token),
            "--leases-dir",
            leases_str,
            "--json",
        ]
    )
    assert renew_proc.returncode == 0, renew_proc.stderr
    renew_data = _parse_json_stdout(renew_proc)
    assert renew_data.get("acquired") is True

    # 4. scale --open-prs 50 --dry-run --json (exit 0)
    scale_proc = _run_cli(["scale", "--open-prs", "50", "--dry-run", "--json"])
    assert scale_proc.returncode == 0, scale_proc.stderr
    scale_data = _parse_json_stdout(scale_proc)
    assert isinstance(scale_data, dict)

    # 5. release --pr 9001 --shard @cos-1 --token <tok> (exit 0)
    release_proc = _run_cli(
        [
            "release",
            "--pr",
            "9001",
            "--shard",
            "@cos-1",
            "--token",
            str(token),
            "--leases-dir",
            leases_str,
            "--json",
        ]
    )
    assert release_proc.returncode == 0, release_proc.stderr

    # 6. verify --pr 9001 --shard @cos-1 --dry-run --leases-dir <tmp> --repo <worktree> --json
    verify_proc = _run_cli(
        [
            "verify",
            "--pr",
            "9001",
            "--shard",
            "@cos-1",
            "--dry-run",
            "--leases-dir",
            leases_str,
            "--repo",
            str(WORKTREE_ROOT),
            "--json",
        ]
    )
    assert verify_proc.returncode in (0, 1), verify_proc.stderr
    verify_data = _parse_json_stdout(verify_proc)
    assert verify_data.get("pr_number") == 9001
    assert verify_data.get("requires_llm_judgment") is True
    assert verify_data.get("llm_judgment_status") == "pending_review"
    assert isinstance(verify_data.get("smartscripts"), dict)
