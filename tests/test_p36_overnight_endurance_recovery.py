"""Tests for P36.4 overnight endurance recovery, quarantine, and health receipts."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from fractalpus.autopilot import immortality, restart_reviver
from fractalpus.autopilot.immortality import (
    DAEMON_STATE_REL_PATH,
    ENDURANCE_RECEIPT_REL_PATH,
    WATCHDOG_STATE_REL_PATH,
    EnduranceHealthReceipt,
    LoadAwareTimeoutConfig,
    SpawnReceipt,
    WatchdogState,
    emit_endurance_health_receipt,
    ensure_autopilot_alive,
    inspect_autopilot_health,
    quarantine_and_repair_state_file,
    rescue_corrupt_daemon_states,
    resolve_gh_timeout_seconds,
)
from fractalpus.autopilot.restart_reviver import (
    REQUIRED_HANDOFF_FIELDS,
    RestartReviver,
    ShiftHandoffVerification,
    UrgentInboxStore,
    quarantine_corrupt_json_file,
    verify_shift_handoff,
)


def _write_valid_shift_capsule(
    shift_dir: Path,
    *,
    slot: str = "l2-p36-4",
    parent_cid: str = "cid-parent-001",
    child_cid: str = "cid-child-002",
    branch: str = "feat/l2-p36-4",
    status: str = "handoff_ready",
) -> dict[str, Any]:
    shift_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "slot": slot,
        "parent_cid": parent_cid,
        "child_cid": child_cid,
        "branch": branch,
        "status": status,
    }
    (shift_dir / "SHIFT_HANDOFF.json").write_text(
        json.dumps(payload, indent=2) + "\n",
        encoding="utf-8",
    )
    (shift_dir / "SHIFT_HANDOFF.md").write_text(
        f"# Shift Handoff: {slot}\n\nParent: {parent_cid}\nChild: {child_cid}\n",
        encoding="utf-8",
    )
    return payload


def _make_git_runner(tag: str = "v7.52.0", commits_since: int = 4, tag_epoch: int = 1_700_000_000):
    def _runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["git", "describe", "--tags"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{tag}\n", stderr="")
        if cmd[:3] == ["git", "rev-list", "--count"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{commits_since}\n", stderr="")
        if cmd[:3] == ["git", "log", "-1"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{tag_epoch}\n", stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unexpected git command")

    return _runner


# ---------------------------------------------------------------------------
# 1. Lossless Pre-Compaction Shift Rotation Verification
# ---------------------------------------------------------------------------


def test_verify_shift_handoff_valid_with_inbox_continuity(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shift_dir = ops_dir / "shifts" / "l2-p36-4"
    _write_valid_shift_capsule(
        shift_dir,
        slot="l2-p36-4",
        parent_cid="cid-gen-1",
        child_cid="cid-gen-2",
        branch="feat/p36-4",
        status="handoff_ready",
    )

    reviver = RestartReviver(ops_dir)
    reviver.inbox.enqueue(
        "cid-gen-1",
        "urgent parent message before compaction",
        sender_cid="cid-l0",
        idempotency_key="msg-parent-1",
    )
    reviver.inbox.enqueue(
        "cid-gen-2",
        "urgent child message across rotation",
        sender_cid="cid-gen-1",
        idempotency_key="msg-child-1",
    )

    result = reviver.verify_shift_rotation(
        shift_dir,
        expected_parent_cid="cid-gen-1",
        expected_child_cid="cid-gen-2",
    )
    assert isinstance(result, ShiftHandoffVerification)
    assert result.valid is True
    assert result.json_present is True
    assert result.md_present is True
    assert result.missing_fields == []
    assert result.parent_cid == "cid-gen-1"
    assert result.child_cid == "cid-gen-2"
    assert result.cid_binding_preserved is True
    assert result.urgent_inbox_pending_count == 2
    assert result.urgent_inbox_zero_drop is True
    assert result.errors == []

    # Deliver after rotation without dropping either message.
    delivered: list[str] = []
    receipt = reviver.inbox.deliver_pending(lambda msg: delivered.append(msg.message) or True)
    assert receipt.delivered == 2
    assert receipt.pending_remaining == 0
    assert delivered == [
        "urgent parent message before compaction",
        "urgent child message across rotation",
    ]


def test_verify_shift_handoff_missing_fields_and_cid_mismatch(tmp_path: Path) -> None:
    shift_dir = tmp_path / ".ops" / "shifts" / "broken-shift"
    shift_dir.mkdir(parents=True, exist_ok=True)
    # Intentionally omit branch and status, and supply mismatched parent/child CIDs.
    (shift_dir / "SHIFT_HANDOFF.json").write_text(
        json.dumps({"slot": "broken-shift", "parent_cid": "cid-a", "child_cid": "cid-b"}),
        encoding="utf-8",
    )
    (shift_dir / "SHIFT_HANDOFF.md").write_text("# Broken handoff\n", encoding="utf-8")

    result = verify_shift_handoff(
        shift_dir,
        expected_parent_cid="cid-expected-parent",
        expected_child_cid="cid-expected-child",
    )
    assert result.valid is False
    assert result.cid_binding_preserved is False
    assert "branch" in result.missing_fields
    assert "status" in result.missing_fields
    for required in ("slot", "parent_cid", "child_cid", "branch", "status"):
        assert required in REQUIRED_HANDOFF_FIELDS


# ---------------------------------------------------------------------------
# 2. Corrupt / NUL-Byte Quarantine & Repair (Active-Worktree Safe)
# ---------------------------------------------------------------------------


def test_quarantine_corrupt_shift_and_inbox_preserves_active_worktree(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shift_dir = ops_dir / "shifts" / "wt-shift"
    shift_dir.mkdir(parents=True, exist_ok=True)

    active_wt = tmp_path / "worktrees" / "active-wt"
    active_wt.mkdir(parents=True, exist_ok=True)
    uncommitted_file = active_wt / "uncommitted.py"
    uncommitted_file.write_text("VALUE = 42\n", encoding="utf-8")

    card_path = shift_dir / "card.json"
    handoff_path = shift_dir / "SHIFT_HANDOFF.json"
    card_path.write_bytes(b"\x00\x00corrupt")
    handoff_path.write_bytes(b"\x00\x00corrupt")

    inbox = UrgentInboxStore(ops_dir)
    inbox.pending_path.write_bytes(b"\x00\x00corrupt")

    ts = 1_700_005_000.0
    inbox_receipt = inbox.repair_if_corrupt(now_epoch=ts)
    assert inbox_receipt["corrupted"] is True
    assert inbox_receipt["repaired"] is True
    assert Path(inbox_receipt["quarantined_path"]).name == f"pending.json.corrupt.{int(ts)}.bak"
    assert json.loads(inbox.pending_path.read_text(encoding="utf-8")) == []

    reviver = RestartReviver(ops_dir)
    shift_receipts = reviver.quarantine_corrupt_shift_files(now_epoch=ts)
    assert len(shift_receipts) == 2
    for rec in shift_receipts:
        assert rec["corrupted"] is True
        assert Path(rec["quarantined_path"]).exists()
        assert ".corrupt." in Path(rec["quarantined_path"]).name
        assert Path(rec["quarantined_path"]).name.endswith(".bak")

    # Direct helper check on missing file returns non-corrupt.
    missing_rec = quarantine_corrupt_json_file(tmp_path / "does_not_exist.json")
    assert missing_rec["corrupted"] is False
    assert missing_rec["reason"] == "missing"

    # Active worktree and uncommitted file remain 100% untouched.
    assert active_wt.is_dir()
    assert uncommitted_file.read_text(encoding="utf-8") == "VALUE = 42\n"


# ---------------------------------------------------------------------------
# 3. Automatic NUL-State & Crashed-Worker Rescue (immortality)
# ---------------------------------------------------------------------------


def test_rescue_corrupt_daemon_states_and_respawn_preserves_worktree(tmp_path: Path) -> None:
    daemon_state = tmp_path / DAEMON_STATE_REL_PATH
    watchdog_state = tmp_path / WATCHDOG_STATE_REL_PATH
    daemon_state.parent.mkdir(parents=True, exist_ok=True)
    watchdog_state.parent.mkdir(parents=True, exist_ok=True)
    daemon_state.write_bytes(b"\x00\x00corrupt-daemon")
    watchdog_state.write_bytes(b"\x00\x00corrupt-watchdog")

    active_wt = tmp_path / "worktrees" / "active-wt"
    active_wt.mkdir(parents=True, exist_ok=True)
    wt_file = active_wt / "work_in_progress.txt"
    wt_file.write_text("keep-me-intact\n", encoding="utf-8")

    # Direct helper verification for a single corrupt file.
    single_target = tmp_path / ".ops" / "single_state.json"
    single_target.parent.mkdir(parents=True, exist_ok=True)
    single_target.write_bytes(b"\x00bad")
    single_rec = quarantine_and_repair_state_file(
        single_target,
        {"status": "clean"},
        now_epoch=1_700_009_000.0,
    )
    assert single_rec.corrupted is True
    assert single_rec.reconstructed is True
    assert json.loads(single_target.read_text(encoding="utf-8")) == {"status": "clean"}

    spawn_calls: list[list[str]] = []

    def _fake_spawn(cmd: list[str], cwd: str | None = None) -> SpawnReceipt:
        spawn_calls.append(list(cmd))
        return SpawnReceipt(
            ok=True,
            pid=4242,
            escape_method="posix_setsid",
            breakaway_requested=False,
            breakaway_applied=True,
            job_independent=True,
            command=list(cmd),
        )

    ts = 1_700_010_000.0
    result = ensure_autopilot_alive(
        tmp_path,
        spawn_fn=_fake_spawn,
        pid_alive_fn=lambda _pid: False,
        now_epoch=ts,
    )
    assert result["ok"] is True
    assert result["action"] == "respawned"
    assert len(spawn_calls) == 1
    assert len(result["quarantined_states"]) == 2

    quarantined_paths = [Path(item["quarantined_path"]) for item in result["quarantined_states"]]
    for qp in quarantined_paths:
        assert qp.exists()
        assert f".corrupt.{int(ts)}.bak" in qp.name

    # Both state files are atomically reconstructed as valid JSON dicts.
    assert isinstance(json.loads(daemon_state.read_text(encoding="utf-8")), dict)
    assert isinstance(json.loads(watchdog_state.read_text(encoding="utf-8")), dict)

    # Calling rescue_corrupt_daemon_states again finds zero corrupt files.
    assert rescue_corrupt_daemon_states(tmp_path, now_epoch=ts + 1.0) == []

    # Active worktree untouched.
    assert active_wt.is_dir()
    assert wt_file.read_text(encoding="utf-8") == "keep-me-intact\n"


# ---------------------------------------------------------------------------
# 4. Autonomous Micro-Release Cadence Health Receipts
# ---------------------------------------------------------------------------


def test_emit_endurance_health_receipt_and_persistence(tmp_path: Path) -> None:
    tag_epoch = 1_700_000_000
    now_epoch = float(tag_epoch + 3600)

    daemon_state = tmp_path / DAEMON_STATE_REL_PATH
    daemon_state.parent.mkdir(parents=True, exist_ok=True)
    daemon_state.write_text(
        json.dumps(
            {
                "status": "running",
                "pid": 1234,
                "last_heartbeat_epoch": now_epoch - 10.0,
                "backpressure": {"cpu_percent": 32.5, "free_ram_gb": 24.0},
            }
        ),
        encoding="utf-8",
    )

    health = inspect_autopilot_health(
        tmp_path,
        pid_alive_fn=lambda pid: pid == 1234,
        now_epoch=now_epoch,
    )
    wd = WatchdogState(total_restarts=2, circuit_open=False)

    receipt = emit_endurance_health_receipt(
        tmp_path,
        health=health,
        watchdog_state=wd,
        quarantined_states=[],
        git_runner=_make_git_runner(tag="v7.52.0", commits_since=4, tag_epoch=tag_epoch),
        now_epoch=now_epoch,
        persist=True,
    )
    assert isinstance(receipt, EnduranceHealthReceipt)
    assert receipt.last_tag == "v7.52.0"
    assert receipt.commits_since_last_tag == 4
    assert receipt.elapsed_since_last_release_sec == 3600.0
    assert receipt.daemon_healthy is True
    assert receipt.zero_babysitting_status == "nominal"
    assert receipt.recovery_count == 2
    assert receipt.quarantined_state_count == 0

    receipt_file = tmp_path / ENDURANCE_RECEIPT_REL_PATH
    assert receipt_file.exists()
    persisted = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert persisted["last_tag"] == "v7.52.0"
    assert persisted["commits_since_last_tag"] == 4
    assert persisted["elapsed_since_last_release_sec"] == 3600.0
    assert persisted["zero_babysitting_status"] == "nominal"

    # Also verify ensure_autopilot_alive persists an endurance receipt.
    alive_result = ensure_autopilot_alive(
        tmp_path,
        pid_alive_fn=lambda pid: pid == 1234,
        now_epoch=now_epoch,
    )
    assert alive_result["action"] == "healthy"
    assert "endurance_receipt" in alive_result
    assert receipt_file.exists()


# ---------------------------------------------------------------------------
# 5. Zero Invented Caps & Load-Aware Timeout Scaling
# ---------------------------------------------------------------------------


def test_exponential_backoff_and_no_invented_caps() -> None:
    for mod in (immortality, restart_reviver):
        public_names = [name for name in dir(mod) if name.isupper()]
        for name in public_names:
            assert not name.startswith("HARD_CAP_")
            assert name != "MAX_SHIFTS"


def test_ensure_autopilot_alive_exponential_backoff(tmp_path: Path) -> None:
    def _spawn(cmd: list[str], cwd: str | None = None) -> SpawnReceipt:
        return SpawnReceipt(
            ok=True,
            pid=9001,
            escape_method="posix_setsid",
            breakaway_requested=False,
            breakaway_applied=True,
            job_independent=True,
            command=list(cmd),
        )

    r1 = ensure_autopilot_alive(
        tmp_path,
        spawn_fn=_spawn,
        pid_alive_fn=lambda _pid: False,
        backoff_base_sec=5.0,
        backoff_max_sec=300.0,
        now_epoch=1000.0,
    )
    assert r1["backoff_sec"] == 5.0

    r2 = ensure_autopilot_alive(
        tmp_path,
        spawn_fn=_spawn,
        pid_alive_fn=lambda _pid: False,
        backoff_base_sec=5.0,
        backoff_max_sec=300.0,
        now_epoch=1006.0,
    )
    assert r2["backoff_sec"] == 10.0

    r3 = ensure_autopilot_alive(
        tmp_path,
        spawn_fn=_spawn,
        pid_alive_fn=lambda _pid: False,
        backoff_base_sec=5.0,
        backoff_max_sec=300.0,
        now_epoch=1020.0,
    )
    assert r3["backoff_sec"] == 20.0


def test_resolve_gh_timeout_scales_under_backpressure() -> None:
    cfg = LoadAwareTimeoutConfig(
        base_timeout_sec=10.0,
        load_floor_sec=30.0,
        cpu_load_threshold=80.0,
        ram_headroom_gb=10.0,
    )
    assert resolve_gh_timeout_seconds({"cpu_percent": 20.0, "free_ram_gb": 32.0}, config=cfg, env={}) == 10.0
    assert resolve_gh_timeout_seconds({"cpu_percent": 92.0, "free_ram_gb": 32.0}, config=cfg, env={}) == 30.0
    assert resolve_gh_timeout_seconds({"cpu_percent": 20.0, "free_ram_gb": 4.0}, config=cfg, env={}) == 30.0
    assert resolve_gh_timeout_seconds({"cpu_percent": 20.0, "free_ram_gb": 32.0}, config=cfg, env={"FRACTALPUS_GH_TIMEOUT_SEC": "45"}) == 45.0
