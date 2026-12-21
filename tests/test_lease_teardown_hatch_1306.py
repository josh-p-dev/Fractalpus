"""Regression tests for Issue #1306: Safe-teardown escape hatch & parent auto-escalation."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import sys
import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, rel_path: str):
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    path = _REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


guard = _load_module("fractal_topology_guard", "hooks/fractal_topology_guard.py")
ops_lease = _load_module("ops_lease", "scripts/ops_lease.py")


def _make_payload(
    ws: Path,
    cmd: str,
    *,
    level: str = "L1",
    cid: str = "conv-test-1306",
) -> dict:
    return {
        "tool_name": "run_command",
        "tool_input": {"CommandLine": cmd},
        "cwd": str(ws),
        "workspacePaths": [str(ws)],
        "conversationId": cid,
        "level": level,
    }


def _seed_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / ".ops").mkdir(parents=True, exist_ok=True)
    return ws


def test_find_active_leases_filters_expired_and_revoked(tmp_path: Path) -> None:
    ws = _seed_workspace(tmp_path)
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)

    active = ops_lease.create_lease(
        role="executor",
        lease_shell=True,
        ttl="30m",
        target_box="gpu-box-1",
        owner_cid="parent-l2",
        lease_id="lease-active",
        repo_root=ws,
        now=now,
    )
    ops_lease.create_lease(
        role="executor",
        ttl="5m",
        target_box="gpu-box-2",
        lease_id="lease-expired",
        repo_root=ws,
        now=now - timedelta(minutes=10),
    )
    ops_lease.create_lease(
        role="executor",
        ttl="30m",
        target_box="gpu-box-3",
        lease_id="lease-revoked",
        repo_root=ws,
        now=now,
    )
    ops_lease.revoke_lease("lease-revoked", repo_root=ws, reason="done", now=now)

    found = ops_lease.find_active_leases(ws, now=now)
    assert [r["lease_id"] for r in found] == [active["lease_id"]]


@pytest.mark.parametrize(
    "cmd",
    [
        "vastai stop instance 12345",
        "vastai show instances",
        "scp -i ~/.ssh/id root@gpu-box:/var/log/train.log ./logs/",
        "vastai show instances; vastai stop instance 12345",
    ],
)
def test_active_lease_grants_safe_teardown_escape_hatch(tmp_path: Path, cmd: str) -> None:
    ws = _seed_workspace(tmp_path)
    ops_lease.create_lease(
        role="executor",
        lease_shell=True,
        ttl="30m",
        target_box="gpu-12345",
        owner_cid="parent-l2-cid",
        lease_id="lease-hatch-1",
        repo_root=ws,
    )
    guard.reset_l1_execution_guard_state()

    res = guard.handle_payload(_make_payload(ws, cmd, level="L1"))
    assert res == {"decision": "allow"} or res == {}


def test_chained_destructive_command_does_not_get_escape_hatch(tmp_path: Path) -> None:
    ws = _seed_workspace(tmp_path)
    ops_lease.create_lease(
        role="executor",
        lease_shell=True,
        ttl="30m",
        target_box="gpu-12345",
        owner_cid="parent-l2-cid",
        lease_id="lease-chain-1",
        repo_root=ws,
    )
    bad_cmd = "vastai stop instance 12345; echo pwn > src/app.py"
    assert not guard._is_safe_teardown_cmd(bad_cmd)

    res = guard.handle_payload(_make_payload(ws, bad_cmd, level="L1"))
    reason = res.get("reason") or res.get("hookSpecificOutput", {}).get("permissionDecisionReason", "")
    decision = res.get("decision") or res.get("hookSpecificOutput", {}).get("permissionDecision", "")
    assert decision == "deny"
    assert "[LEASE AUTO-ESCALATION]" in reason


def test_expired_or_revoked_lease_does_not_grant_escape_hatch(tmp_path: Path) -> None:
    ws = _seed_workspace(tmp_path)
    old_now = datetime.now(timezone.utc) - timedelta(hours=2)
    ops_lease.create_lease(
        role="executor",
        lease_shell=True,
        ttl="5m",
        target_box="gpu-expired",
        lease_id="lease-exp-1",
        repo_root=ws,
        now=old_now,
    )
    ops_lease.create_lease(
        role="executor",
        lease_shell=True,
        ttl="30m",
        target_box="gpu-revoked",
        lease_id="lease-rev-1",
        repo_root=ws,
    )
    ops_lease.revoke_lease("lease-rev-1", repo_root=ws, reason="finished")

    assert guard._find_active_ops_leases(ws) == []
    # Trigger a hard block via L1 illegal tier launch (L1 -> L4)
    res = guard.handle_payload(
        _make_payload(ws, "fractalpus bus launch-one --level L4 --role worker", level="L1")
    )
    decision = res.get("decision") or res.get("hookSpecificOutput", {}).get("permissionDecision", "")
    reason = res.get("reason") or res.get("hookSpecificOutput", {}).get("permissionDecisionReason", "")
    assert decision == "deny"
    assert "[LEASE AUTO-ESCALATION]" not in reason
    assert not (ws / ".ops" / "leases" / "escalations.jsonl").exists()


def test_hard_block_with_active_lease_records_parent_escalation(tmp_path: Path) -> None:
    ws = _seed_workspace(tmp_path)
    ops_lease.create_lease(
        role="executor",
        lease_shell=True,
        ttl="30m",
        target_box="vastai://998877",
        owner_cid="parent-l2-99",
        lease_id="lease-esc-1",
        repo_root=ws,
    )

    res = guard.handle_payload(
        _make_payload(ws, "fractalpus bus launch-one --level L4 --role worker", level="L1", cid="stranded-l1")
    )
    decision = res.get("decision") or res.get("hookSpecificOutput", {}).get("permissionDecision", "")
    reason = res.get("reason") or res.get("hookSpecificOutput", {}).get("permissionDecisionReason", "")
    assert decision == "deny"
    assert "[LEASE AUTO-ESCALATION]" in reason
    assert "lease-esc-1" in reason

    esc_file = ws / ".ops" / "leases" / "escalations.jsonl"
    assert esc_file.is_file()
    events = [json.loads(line) for line in esc_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(events) == 1
    ev = events[0]
    assert ev["event"] == "lease_hard_block_escalation"
    assert ev["conversation_id"] == "stranded-l1"
    assert ev["level"] == "L1"
    assert ev["active_lease_ids"] == ["lease-esc-1"]
    assert ev["target_boxes"] == ["vastai://998877"]
    assert ev["owner_cids"] == ["parent-l2-99"]


def test_stranded_gpu_incident_replay_end_to_end_fake_provider(tmp_path: Path) -> None:
    """Replay a stranded GPU incident through real lease, guard, and escalation paths."""
    ws = _seed_workspace(tmp_path)

    # Fake GPU provider state
    provider_state = {"instance_id": "424242", "status": "running", "logs_pulled": False}

    def fake_provider_exec(cmd: str) -> None:
        if cmd.startswith("vastai stop "):
            provider_state["status"] = "stopped"
        elif cmd.startswith("scp "):
            provider_state["logs_pulled"] = True

    # 1. Lease acquired for GPU box
    lease = ops_lease.create_lease(
        role="executor",
        lease_shell=True,
        ttl="45m",
        target_box="vastai://424242",
        owner_cid="parent-l2-gpu",
        lease_id="lease-incident-42",
        repo_root=ws,
    )

    # 2. Session hits a hard block (e.g., illegal write bypass) -> parent auto-escalation fires
    blocked = guard.handle_payload(
        _make_payload(ws, "echo boom > src/model.py", level="L1", cid="incident-worker")
    )
    decision = blocked.get("decision") or blocked.get("hookSpecificOutput", {}).get("permissionDecision", "")
    assert decision == "deny"

    esc_file = ws / ".ops" / "leases" / "escalations.jsonl"
    assert esc_file.is_file()
    esc_events = [json.loads(line) for line in esc_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(esc_events) == 1
    assert esc_events[0]["active_lease_ids"] == [lease["lease_id"]]

    # 3. Operator/session executes safe-teardown sequence: show -> scp logs -> stop
    for safe_cmd in (
        f"vastai show instance {provider_state['instance_id']}",
        f"scp root@vast-{provider_state['instance_id']}:/tmp/run.log ./logs/",
        f"vastai stop instance {provider_state['instance_id']}",
    ):
        allowed = guard.handle_payload(_make_payload(ws, safe_cmd, level="L1", cid="incident-worker"))
        assert allowed == {"decision": "allow"} or allowed == {}, f"Expected allow for {safe_cmd}, got {allowed}"
        fake_provider_exec(safe_cmd)

    assert provider_state["logs_pulled"] is True
    assert provider_state["status"] == "stopped"

    # 4. Revoke lease after teardown
    ops_lease.revoke_lease(lease["lease_id"], repo_root=ws, reason="incident teardown complete")
    assert ops_lease.find_active_leases(ws) == []
