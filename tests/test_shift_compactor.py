"""Unit, integration, CLI, and live read-only smoke tests for shift_compactor."""
from __future__ import annotations

import ctypes
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.consolidation import shift_compactor as sc

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_SCRIPT = REPO_ROOT / "scripts" / "shift_compactor.py"


def _write_json(path: Path, payload: Any) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    path.write_bytes(raw)
    return raw


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _active_live_schema_card(cid: str, *, updated_utc: str = "2026-12-24T01:00:00Z") -> dict[str, Any]:
    """Minimal real-world active shift card with no explicit status field."""
    return {
        "conversation_id": cid,
        "slot": "l2_sample",
        "created_utc": "2026-12-24T00:00:00Z",
        "updated_utc": updated_utc,
        "level": "L2",
        "role": "feature_coordinator",
    }


def _create_budget_ledger(db_path: Path) -> None:
    """Create a temp SQLite budget ledger matching the live production schema."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE scope_caps (
                scope_key TEXT PRIMARY KEY,
                cap_usd TEXT NOT NULL,
                window_seconds TEXT
            );
            CREATE TABLE reservations (
                reservation_id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                scope_key TEXT NOT NULL,
                window_id TEXT NOT NULL,
                estimated_usd TEXT NOT NULL,
                actual_usd TEXT,
                overage_usd TEXT,
                refund_usd TEXT,
                state TEXT NOT NULL CHECK(state IN ('RESERVED','COMMITTED','ROLLED_BACK','EXPIRED')),
                lease_ttl_s REAL NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                committed_at REAL,
                rolled_back_at REAL,
                expired_at REAL,
                rollback_reason TEXT
            );
            CREATE TABLE window_spend (
                scope_key TEXT NOT NULL,
                window_id TEXT NOT NULL,
                spent_usd TEXT NOT NULL,
                PRIMARY KEY (scope_key, window_id)
            );
            """
        )
        conn.execute(
            "INSERT INTO scope_caps (scope_key, cap_usd, window_seconds) VALUES (?, ?, ?)",
            ("global", "10.00", "3600"),
        )
        conn.execute(
            "INSERT INTO scope_caps (scope_key, cap_usd, window_seconds) VALUES (?, ?, ?)",
            ("wave6", "5.00", "7200"),
        )
        conn.executemany(
            """
            INSERT INTO reservations (
                reservation_id, agent_id, scope_key, window_id,
                estimated_usd, actual_usd, state,
                lease_ttl_s, created_at, expires_at, committed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("r1", "a1", "global", "w1", "1.25", "1.00", "COMMITTED", 60.0, 100.0, 160.0, 120.0),
                ("r2", "a2", "global", "w1", "0.50", "0.40", "COMMITTED", 60.0, 101.0, 161.0, 130.0),
                ("r3", "a3", "wave6", "w2", "2.00", None, "RESERVED", 60.0, 102.0, 162.0, None),
                ("r4", "a4", "wave6", "w2", "0.75", "0.00", "ROLLED_BACK", 60.0, 103.0, 163.0, None),
            ],
        )
        conn.executemany(
            "INSERT INTO window_spend (scope_key, window_id, spent_usd) VALUES (?, ?, ?)",
            [
                ("global", "w1", "1.40"),
                ("wave6", "w2", "0.25"),
            ],
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. is_pid_alive
# ---------------------------------------------------------------------------


def test_is_pid_alive_current_and_invalid_pids() -> None:
    assert sc.is_pid_alive(os.getpid()) is True
    for bad_pid in (0, -1, -42, False, True, "123", None, 999_999_999):
        assert sc.is_pid_alive(bad_pid) is False  # type: ignore[arg-type]


def _make_fake_kernel32(
    *,
    open_handle: int,
    last_error: int,
    exit_code: int,
    exit_ok: int = 1,
    closed_handles: list[int],
) -> Any:
    def _open_process(access: int, inherit: bool, pid: int) -> int:
        return open_handle

    def _get_exit_code(handle: int, out_ptr: Any) -> int:
        target = getattr(out_ptr, "_obj", None)
        if target is None:
            target = getattr(out_ptr, "contents", out_ptr)
        target.value = exit_code
        return exit_ok

    def _close_handle(handle: int) -> int:
        closed_handles.append(handle)
        return 1

    def _get_last_error() -> int:
        return last_error

    class _FakeKernel32:
        OpenProcess = staticmethod(_open_process)
        GetExitCodeProcess = staticmethod(_get_exit_code)
        CloseHandle = staticmethod(_close_handle)
        GetLastError = staticmethod(_get_last_error)

    # Expose functions directly so assigning .argtypes / .restype succeeds if attempted.
    inst = _FakeKernel32()
    inst.OpenProcess = _open_process  # type: ignore[assignment]
    inst.GetExitCodeProcess = _get_exit_code  # type: ignore[assignment]
    inst.CloseHandle = _close_handle  # type: ignore[assignment]
    inst.GetLastError = _get_last_error  # type: ignore[assignment]
    return inst


@pytest.mark.parametrize(
    ("open_handle", "last_error", "exit_code", "expected", "expect_closed"),
    [
        (0, 5, 0, True, False),        # ERROR_ACCESS_DENIED -> alive
        (0, 87, 0, False, False),      # ERROR_INVALID_PARAMETER -> dead
        (42, 0, 259, True, True),      # STILL_ACTIVE -> alive + CloseHandle
        (99, 0, 0, False, True),       # exited (0) -> dead + CloseHandle
    ],
)
def test_is_pid_alive_mocked_windows(
    monkeypatch: pytest.MonkeyPatch,
    open_handle: int,
    last_error: int,
    exit_code: int,
    expected: bool,
    expect_closed: bool,
) -> None:
    closed: list[int] = []
    fake_k32 = _make_fake_kernel32(
        open_handle=open_handle,
        last_error=last_error,
        exit_code=exit_code,
        closed_handles=closed,
    )
    monkeypatch.setattr(sc.os, "name", "nt")
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, use_last_error=True: fake_k32, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: last_error, raising=False)

    assert sc.is_pid_alive(12345) is expected
    if expect_closed:
        assert closed == [open_handle]
    else:
        assert closed == []


def test_is_pid_alive_mocked_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sc.os, "name", "posix")

    monkeypatch.setattr(sc.os, "kill", lambda pid, sig: None)
    assert sc.is_pid_alive(4321) is True

    def _perm_error(pid: int, sig: int) -> None:
        raise PermissionError("EPERM")

    monkeypatch.setattr(sc.os, "kill", _perm_error)
    assert sc.is_pid_alive(4321) is True

    def _lookup_error(pid: int, sig: int) -> None:
        raise ProcessLookupError("ESRCH")

    monkeypatch.setattr(sc.os, "kill", _lookup_error)
    assert sc.is_pid_alive(4321) is False


# ---------------------------------------------------------------------------
# 2. classify_shift_card
# ---------------------------------------------------------------------------


def test_classify_shift_card_active_and_non_shift(tmp_path: Path) -> None:
    # Active card with explicit status
    active_status = tmp_path / "cid-active.json"
    _write_json(active_status, {"conversation_id": "cid-active", "status": "active"})
    compactable, reason, meta = sc.classify_shift_card(active_status)
    assert compactable is False
    assert meta["is_shift_card"] is True
    assert "active" in reason

    # Active card with NO status key (real live schema)
    active_no_status = tmp_path / "cid-live.json"
    _write_json(active_no_status, _active_live_schema_card("cid-live"))
    compactable, reason, meta = sc.classify_shift_card(active_no_status)
    assert compactable is False
    assert reason == "active_or_unretired"
    assert meta["is_shift_card"] is True
    assert meta["conversation_id"] == "cid-live"

    # Registry file without conversation_id
    registry = tmp_path / "l0_shifts_registry.json"
    _write_json(registry, {"project_id": "x", "conversations": []})
    compactable, reason, meta = sc.classify_shift_card(registry)
    assert compactable is False
    assert reason == "non_shift_missing_conversation_id"
    assert meta["is_shift_card"] is False

    # Malformed JSON
    malformed = tmp_path / "broken.json"
    malformed.write_text("{not valid json", encoding="utf-8")
    compactable, reason, meta = sc.classify_shift_card(malformed)
    assert compactable is False
    assert reason == "invalid_json"
    assert meta["is_shift_card"] is False

    # Non-dict JSON (list)
    non_dict = tmp_path / "list.json"
    _write_json(non_dict, [1, 2, 3])
    compactable, reason, meta = sc.classify_shift_card(non_dict)
    assert compactable is False
    assert reason == "non_dict_json"
    assert meta["is_shift_card"] is False


@pytest.mark.parametrize(
    "marker",
    [
        {"retired": True},
        {"archived": True},
        {"status": "completed"},
        {"retired_utc": "2026-12-24T00:00:00Z"},
    ],
)
def test_classify_shift_card_terminal_markers(tmp_path: Path, marker: dict[str, Any]) -> None:
    card_path = tmp_path / "cid-retired.json"
    payload: dict[str, Any] = {
        "conversation_id": "cid-retired",
        "slot": "l3_done",
        "created_utc": "2026-12-23T12:00:00Z",
        "updated_utc": "2026-12-24T00:00:00Z",
    }
    payload.update(marker)
    _write_json(card_path, payload)

    compactable, reason, meta = sc.classify_shift_card(card_path)
    assert compactable is True
    assert reason
    assert meta["is_shift_card"] is True
    assert meta["filename"] == "cid-retired.json"
    assert meta["date_partition"] == "2026-12-24"
    for required_key in (
        "filename",
        "path",
        "conversation_id",
        "slot",
        "status",
        "retired",
        "archived",
        "retired_utc",
        "updated_utc",
        "created_utc",
        "bytes",
        "is_shift_card",
        "date_partition",
    ):
        assert required_key in meta


def test_classify_shift_card_contradiction_fail_closed(tmp_path: Path) -> None:
    card_path = tmp_path / "cid-contradiction.json"
    _write_json(
        card_path,
        {
            "conversation_id": "cid-contradiction",
            "status": "active",
            "retired_utc": "2026-12-24T00:00:00Z",
        },
    )
    compactable, _reason, meta = sc.classify_shift_card(card_path)
    assert compactable is False
    assert meta["is_shift_card"] is True


# ---------------------------------------------------------------------------
# 3. compact_retired_shifts
# ---------------------------------------------------------------------------


def test_compact_retired_shifts_missing_dir(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist"
    result = sc.compact_retired_shifts(missing, dry_run=True)
    assert result["exists"] is False
    assert result["total_files_scanned"] == 0
    assert result["eligible_retired_count"] == 0
    assert result["bytes_reclaimable"] == 0


def test_compact_retired_shifts_dry_run_and_apply_and_non_clobber(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()

    # Active cards (explicit + no-status real schema)
    active_raw = _write_json(
        shifts_dir / "cid-active.json",
        {"conversation_id": "cid-active", "status": "active"},
    )
    no_status_raw = _write_json(
        shifts_dir / "cid-live.json",
        _active_live_schema_card("cid-live"),
    )
    # Registry & lock file
    registry_raw = _write_json(
        shifts_dir / "l0_shifts_registry.json",
        {"project_id": "proj", "conversations": []},
    )
    lock_file = shifts_dir / "cid-active.json.lock"
    lock_file.write_text("lock", encoding="utf-8")

    # Retired cards across 2 date partitions
    ret1_raw = _write_json(
        shifts_dir / "cid-ret-1.json",
        {
            "conversation_id": "cid-ret-1",
            "status": "completed",
            "retired_utc": "2026-12-20T05:00:00Z",
        },
    )
    ret2_raw = _write_json(
        shifts_dir / "cid-ret-2.json",
        {
            "conversation_id": "cid-ret-2",
            "retired": True,
            "retired_utc": "2026-12-21T06:00:00Z",
        },
    )

    # Dry-run: zero disk writes
    dry_res = sc.compact_retired_shifts(shifts_dir, dry_run=True)
    assert dry_res["exists"] is True
    assert dry_res["dry_run"] is True
    assert dry_res["total_files_scanned"] == 5
    assert dry_res["eligible_retired_count"] == 2
    assert dry_res["active_preserved_count"] == 2
    assert dry_res["non_shift_preserved_count"] == 1
    assert dry_res["bytes_reclaimable"] == len(ret1_raw) + len(ret2_raw)
    assert dry_res["date_partitions"] == {"2026-12-20": 1, "2026-12-21": 1}
    assert len(dry_res["archives_planned"]) == len(dry_res["date_partitions"])
    assert not (shifts_dir / "archive").exists()
    assert (shifts_dir / "cid-ret-1.json").exists()
    assert (shifts_dir / "cid-ret-2.json").exists()

    # Apply: archive, verify SHA-256 & index, unlink ONLY retired JSONs
    apply_res = sc.compact_retired_shifts(shifts_dir, dry_run=False)
    assert apply_res["dry_run"] is False
    assert apply_res["verified_integrity"] is True
    assert apply_res["archived_count"] == 2
    assert apply_res["unlinked_count"] == 2
    assert apply_res["bytes_reclaimed"] == len(ret1_raw) + len(ret2_raw)

    # Preserved files untouched
    assert (shifts_dir / "cid-active.json").read_bytes() == active_raw
    assert (shifts_dir / "cid-live.json").read_bytes() == no_status_raw
    assert (shifts_dir / "l0_shifts_registry.json").read_bytes() == registry_raw
    assert lock_file.exists()

    # Retired files unlinked
    assert not (shifts_dir / "cid-ret-1.json").exists()
    assert not (shifts_dir / "cid-ret-2.json").exists()

    archive_dir = shifts_dir / "archive"
    arc_20 = archive_dir / "shifts_2026-12-20.tar.gz"
    arc_21 = archive_dir / "shifts_2026-12-21.tar.gz"
    assert arc_20.exists()
    assert arc_21.exists()

    with tarfile.open(arc_20, "r:gz") as tf:
        members = [m for m in tf.getmembers() if m.isfile()]
        assert [m.name for m in members] == ["cid-ret-1.json"]
        extracted = tf.extractfile(members[0])
        assert extracted is not None
        assert extracted.read() == ret1_raw

    index_path = archive_dir / "archive_index.jsonl"
    assert index_path.exists()
    index_rows = [json.loads(line) for line in index_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    by_cid = {row["conversation_id"]: row for row in index_rows}
    assert by_cid["cid-ret-1"]["sha256"] == _sha256(ret1_raw)
    assert by_cid["cid-ret-2"]["sha256"] == _sha256(ret2_raw)

    # Second apply on same date partition must NOT clobber shifts_2026-12-20.tar.gz
    arc_20_before = arc_20.read_bytes()
    ret3_raw = _write_json(
        shifts_dir / "cid-ret-3.json",
        {
            "conversation_id": "cid-ret-3",
            "archived": True,
            "retired_utc": "2026-12-20T09:00:00Z",
        },
    )
    apply_res_2 = sc.compact_retired_shifts(shifts_dir, dry_run=False)
    assert apply_res_2["archived_count"] == 1
    assert apply_res_2["unlinked_count"] == 1
    assert arc_20.read_bytes() == arc_20_before

    arc_20_001 = archive_dir / "shifts_2026-12-20_001.tar.gz"
    assert arc_20_001.exists()
    with tarfile.open(arc_20_001, "r:gz") as tf:
        members = [m for m in tf.getmembers() if m.isfile()]
        assert [m.name for m in members] == ["cid-ret-3.json"]
        extracted = tf.extractfile(members[0])
        assert extracted is not None
        assert extracted.read() == ret3_raw

    index_rows_after = [
        json.loads(line) for line in index_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert len(index_rows_after) >= len(index_rows) + 1
    assert any(r["conversation_id"] == "cid-ret-3" and r["sha256"] == _sha256(ret3_raw) for r in index_rows_after)


def test_compact_retired_shifts_integrity_failure_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    ret_path = shifts_dir / "cid-ret-corrupt.json"
    ret_raw = _write_json(
        ret_path,
        {
            "conversation_id": "cid-ret-corrupt",
            "retired": True,
            "retired_utc": "2026-12-22T10:00:00Z",
        },
    )

    real_open = tarfile.open

    class _CorruptReadTar:
        def __init__(self, inner: tarfile.TarFile) -> None:
            self._inner = inner

        def __enter__(self) -> _CorruptReadTar:
            self._inner.__enter__()
            return self

        def __exit__(self, *exc: Any) -> Any:
            return self._inner.__exit__(*exc)

        def getmembers(self) -> list[tarfile.TarInfo]:
            return self._inner.getmembers()

        def extractfile(self, member: tarfile.TarInfo) -> io.BytesIO:
            return io.BytesIO(b"CORRUPTED_BYTES")

    def _patched_open(*args: Any, **kwargs: Any) -> Any:
        mode = kwargs.get("mode") if "mode" in kwargs else (args[1] if len(args) > 1 else "r")
        handle = real_open(*args, **kwargs)
        if mode == "r:gz":
            return _CorruptReadTar(handle)
        return handle

    monkeypatch.setattr(tarfile, "open", _patched_open)

    with pytest.raises(RuntimeError):
        sc.compact_retired_shifts(shifts_dir, dry_run=False)

    # Fail-closed: source file MUST NOT be unlinked
    assert ret_path.exists()
    assert ret_path.read_bytes() == ret_raw


# ---------------------------------------------------------------------------
# 4. prune_bus_watches
# ---------------------------------------------------------------------------


def test_prune_bus_watches_missing_file(tmp_path: Path) -> None:
    res = sc.prune_bus_watches(tmp_path, dry_run=True)
    assert res["exists"] is False
    assert res["pruned_count"] == 0
    assert res["kept_count"] == 0
    assert res["rewritten"] is False


def test_prune_bus_watches_rules_and_atomicity(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops"
    shifts_dir = tmp_path / "shifts"
    ops_dir.mkdir()
    shifts_dir.mkdir()

    # Retired parent shift card + active parent shift card
    _write_json(
        shifts_dir / "parent-retired.json",
        {
            "conversation_id": "parent-retired",
            "retired": True,
            "retired_utc": "2026-12-20T00:00:00Z",
        },
    )
    _write_json(
        shifts_dir / "parent-active.json",
        _active_live_schema_card("parent-active"),
    )

    existing_manifest = ops_dir / "active_manifest.json"
    existing_manifest.write_text("{}", encoding="utf-8")

    now = datetime.now(timezone.utc)
    recent_ts = _iso_utc(now - timedelta(minutes=10))
    old_ts = _iso_utc(now - timedelta(hours=48))

    watches_payload = {
        "schema_version": "1.0",
        "custom_meta": "keep-me",
        "watches": {
            "w-completed": {"status": "completed", "updated_utc": recent_ts},
            "w-done": {"status": "done", "updated_utc": recent_ts},
            "w-expired": {"status": "expired", "updated_utc": recent_ts},
            "w-cancelled": {"status": "cancelled", "updated_utc": recent_ts},
            "w-retired": {"status": "retired", "updated_utc": recent_ts},
            "w-dead-pid": {"status": "active", "pid": 9001, "updated_utc": recent_ts},
            "w-retired-parent": {
                "status": "active",
                "parent_cid": "parent-retired",
                "manifest_path": str(existing_manifest),
                "updated_utc": recent_ts,
            },
            "w-missing-manifest": {
                "status": "active",
                "manifest_path": str(ops_dir / "gone_manifest.json"),
                "updated_utc": recent_ts,
            },
            "w-ttl-expired": {
                "status": "active",
                "manifest_path": str(existing_manifest),
                "updated_utc": old_ts,
            },
            "w-keep-live-pid": {
                "status": "active",
                "pid": 4242,
                "manifest_path": str(ops_dir / "missing_but_live_pid.json"),
                "updated_utc": old_ts,
            },
            "w-keep-recent": {
                "status": "active",
                "parent_cid": "parent-active",
                "manifest_path": str(existing_manifest),
                "updated_utc": recent_ts,
            },
        },
    }
    watches_path = ops_dir / "bus_watches.json"
    original_bytes = _write_json(watches_path, watches_payload)

    def _fake_alive(pid: int) -> bool:
        return pid == 4242

    # Dry-run: zero disk writes
    dry_res = sc.prune_bus_watches(
        ops_dir,
        shifts_dir=shifts_dir,
        dry_run=True,
        ttl_hours=12.0,
        pid_alive_fn=_fake_alive,
    )
    assert dry_res["exists"] is True
    assert dry_res["dry_run"] is True
    assert dry_res["total_watches_scanned"] == 11
    assert dry_res["pruned_count"] == 9
    assert dry_res["kept_count"] == 2
    assert dry_res["pruned_by_reason"] == {
        "completed_or_terminal_status": 5,
        "dead_pid": 1,
        "retired_parent_shift": 1,
        "missing_manifest_no_live_pid": 1,
        "ttl_expired_no_live_pid": 1,
    }
    assert set(dry_res["kept_watch_ids"]) == {"w-keep-live-pid", "w-keep-recent"}
    assert dry_res["rewritten"] is False
    assert watches_path.read_bytes() == original_bytes

    # Apply: atomic rewrite preserving surviving watches + top-level keys
    apply_res = sc.prune_bus_watches(
        ops_dir,
        shifts_dir=shifts_dir,
        dry_run=False,
        ttl_hours=12.0,
        pid_alive_fn=_fake_alive,
    )
    assert apply_res["dry_run"] is False
    assert apply_res["rewritten"] is True
    assert apply_res["pruned_count"] == 9
    assert apply_res["kept_count"] == 2

    updated = json.loads(watches_path.read_text(encoding="utf-8"))
    assert updated["schema_version"] == "1.0"
    assert updated["custom_meta"] == "keep-me"
    assert set(updated["watches"].keys()) == {"w-keep-live-pid", "w-keep-recent"}


# ---------------------------------------------------------------------------
# 5. compute_cost_efficiency_receipt
# ---------------------------------------------------------------------------


def test_compute_cost_efficiency_receipt_measured_and_ro_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = tmp_path / "ops"
    ops_dir.mkdir()
    db_path = ops_dir / "budget_ledger.db"
    _create_budget_ledger(db_path)
    db_bytes_before = db_path.read_bytes()

    jev_path = ops_dir / "jev_receipts.jsonl"
    jev_lines = [
        json.dumps({"caller_scope": "jev_watch", "cache_hit": True, "cost_usd_est": 0.001, "error_code": None, "fallback_reason": None}),
        json.dumps({"caller_scope": "jev_watch", "cache_hit": False, "cost_usd_est": 0.002, "error_code": None, "fallback_reason": None}),
        json.dumps({"caller_scope": "ask_pack", "cache_hit": True, "cost_usd_est": 0.003, "error_code": "HTTP_500", "fallback_reason": "timeout"}),
        "{malformed-jev-line",
    ]
    jev_path.write_text("\n".join(jev_lines) + "\n", encoding="utf-8")

    exec_path = ops_dir / "smartscripts" / "exec_receipts.jsonl"
    exec_path.parent.mkdir(parents=True, exist_ok=True)
    exec_lines = [
        json.dumps({"execution_mode": "live", "hit_or_miss": "hit", "fallback_to_system2": False, "baseline_tokens_saved": 1200, "latency_ms": 10.0}),
        json.dumps({"execution_mode": "live", "hit_or_miss": "hit", "fallback_to_system2": False, "baseline_tokens_saved": 800, "latency_ms": 20.0}),
        json.dumps({"execution_mode": "dry_run", "hit_or_miss": "dry_run", "fallback_to_system2": False, "baseline_tokens_saved": 0, "latency_ms": 30.0}),
        json.dumps({"execution_mode": "live", "hit_or_miss": "miss", "fallback_to_system2": True, "baseline_tokens_saved": 0, "latency_ms": 40.0}),
        "not-json",
    ]
    exec_path.write_text("\n".join(exec_lines) + "\n", encoding="utf-8")

    connect_calls: list[tuple[str, dict[str, Any]]] = []
    real_connect = sqlite3.connect

    def _spy_connect(database: str, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        connect_calls.append((str(database), dict(kwargs)))
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", _spy_connect)

    receipt = sc.compute_cost_efficiency_receipt(ops_dir)

    # Strictly read-only SQLite URI access
    assert len(connect_calls) == 1
    db_uri, db_kwargs = connect_calls[0]
    assert "mode=ro" in db_uri
    assert db_kwargs.get("uri") is True
    assert db_path.read_bytes() == db_bytes_before

    assert receipt["evidence_class"] == "measured_live_telemetry"
    assert "token_savings_pct" not in receipt
    assert "focus_theft_events" not in receipt

    # Budget ledger checks
    ledger = receipt["budget_ledger"]
    assert ledger["exists"] is True
    assert ledger["scope_caps"]["row_count"] == 2
    assert ledger["reservations"]["total"] == 4
    assert ledger["reservations"]["by_state"]["COMMITTED"] == 2
    assert ledger["reservations"]["by_state"]["RESERVED"] == 1
    assert ledger["reservations"]["by_state"]["ROLLED_BACK"] == 1
    assert ledger["reservations"]["total_estimated_usd"] == pytest.approx(4.50)
    assert ledger["reservations"]["total_actual_usd"] == pytest.approx(1.40)
    assert ledger["window_spend"]["row_count"] == 2
    assert ledger["window_spend"]["total_spent_usd"] == pytest.approx(1.65)

    # JEV receipts checks
    jev = receipt["jev_receipts"]
    assert jev["exists"] is True
    assert jev["total_calls"] == 3
    assert jev["cache_hits"] == 2
    assert jev["cache_hit_rate"] == pytest.approx(2 / 3)
    assert jev["total_cost_usd_est"] == pytest.approx(0.006)
    assert jev["error_count"] == 1
    assert jev["fallback_count"] == 1
    assert jev["malformed_lines"] == 1
    assert jev["by_caller_scope"]["jev_watch"] == 2
    assert jev["by_caller_scope"]["ask_pack"] == 1

    # SmartScripts exec receipts checks
    ss = receipt["smartscripts_exec_receipts"]
    assert ss["exists"] is True
    assert ss["total_executions"] == 4
    assert ss["live_hits"] == 2
    assert ss["dry_run_count"] == 1
    assert ss["fallback_count"] == 1
    assert ss["baseline_tokens_saved_total"] == 2000
    assert ss["mean_latency_ms"] == pytest.approx(25.0)
    assert ss["malformed_lines"] == 1


def test_compute_cost_efficiency_receipt_no_files(tmp_path: Path) -> None:
    empty_ops = tmp_path / "empty_ops"
    empty_ops.mkdir()
    receipt = sc.compute_cost_efficiency_receipt(empty_ops)
    assert receipt["evidence_class"] == "no_telemetry_files"
    assert receipt["budget_ledger"]["exists"] is False
    assert receipt["jev_receipts"]["exists"] is False
    assert receipt["smartscripts_exec_receipts"]["exists"] is False


# ---------------------------------------------------------------------------
# 6. CLI & conditional live read-only smoke test
# ---------------------------------------------------------------------------


def test_cli_dry_run_apply_and_mutually_exclusive(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops"
    shifts_dir = tmp_path / "shifts"
    ops_dir.mkdir()
    shifts_dir.mkdir()

    _write_json(
        shifts_dir / "cid-ret.json",
        {"conversation_id": "cid-ret", "retired": True, "retired_utc": "2026-12-23T00:00:00Z"},
    )
    _write_json(shifts_dir / "cid-live.json", _active_live_schema_card("cid-live"))
    _write_json(
        ops_dir / "bus_watches.json",
        {
            "watches": {
                "w-done": {"status": "done", "updated_utc": "2026-12-23T00:00:00Z"},
            }
        },
    )

    # Dry-run
    proc_dry = subprocess.run(
        [
            sys.executable,
            "-B",
            str(CLI_SCRIPT),
            "--ops-dir",
            str(ops_dir),
            "--shifts-dir",
            str(shifts_dir),
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_dry.returncode == 0, proc_dry.stderr
    dry_report = json.loads(proc_dry.stdout)
    assert dry_report["dry_run"] is True
    assert dry_report["shift_compaction"]["eligible_retired_count"] == 1
    assert dry_report["watch_pruning"]["pruned_count"] == 1
    assert not (shifts_dir / "archive").exists()
    assert (shifts_dir / "cid-ret.json").exists()

    # Mutually exclusive flags -> non-zero exit
    proc_bad = subprocess.run(
        [
            sys.executable,
            "-B",
            str(CLI_SCRIPT),
            "--ops-dir",
            str(ops_dir),
            "--shifts-dir",
            str(shifts_dir),
            "--dry-run",
            "--apply",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bad.returncode != 0

    # Apply
    proc_apply = subprocess.run(
        [
            sys.executable,
            "-B",
            str(CLI_SCRIPT),
            "--ops-dir",
            str(ops_dir),
            "--shifts-dir",
            str(shifts_dir),
            "--apply",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_apply.returncode == 0, proc_apply.stderr
    apply_report = json.loads(proc_apply.stdout)
    assert apply_report["dry_run"] is False
    assert apply_report["shift_compaction"]["archived_count"] == 1
    assert apply_report["shift_compaction"]["unlinked_count"] == 1
    assert not (shifts_dir / "cid-ret.json").exists()
    assert (shifts_dir / "cid-live.json").exists()
    assert apply_report["watch_pruning"]["pruned_count"] == 1
    assert apply_report["watch_pruning"]["rewritten"] is True


def test_cli_live_read_only_smoke() -> None:
    live_ops = REPO_ROOT / ".ops"
    live_shifts = REPO_ROOT.parent / "Fractalpus-ops" / "shifts"
    if not (live_ops.is_dir() and live_shifts.is_dir()):
        pytest.skip("Live .ops or sibling Fractalpus-ops/shifts directory not present")

    archive_existed = (live_shifts / "archive").exists()
    watches_path = live_ops / "bus_watches.json"
    watches_bytes_before = watches_path.read_bytes() if watches_path.exists() else None

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(CLI_SCRIPT),
            "--ops-dir",
            str(live_ops),
            "--shifts-dir",
            str(live_shifts),
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["dry_run"] is True
    assert "shift_compaction" in report
    assert "watch_pruning" in report
    assert "cost_efficiency" in report

    # Confirm zero disk writes
    if not archive_existed:
        assert not (live_shifts / "archive").exists()
    if watches_bytes_before is not None:
        assert watches_path.read_bytes() == watches_bytes_before


# ---------------------------------------------------------------------------
# 7. Wave 7 Crucible Cure Regressions (#1726, #1728.1, #1730.4)
# ---------------------------------------------------------------------------


def test_read_budget_ledger_wal_no_sidecars_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WAL-mode DBs never create -wal/-shm sidecars in ops_dir, with or without active -wal."""
    # Case A: WAL-mode DB closed cleanly with zero -wal/-shm sidecars present.
    ops_clean = tmp_path / "ops_clean"
    ops_clean.mkdir()
    db_clean = ops_clean / "budget_ledger.db"
    _create_budget_ledger(db_clean)
    conn = sqlite3.connect(str(db_clean))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        sidecar = ops_clean / f"budget_ledger.db{suffix}"
        if sidecar.exists():
            sidecar.unlink()

    uris_seen: list[str] = []
    real_connect = sqlite3.connect

    def _spy_connect(database: str, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        uris_seen.append(str(database))
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", _spy_connect)

    receipt_clean = sc.compute_cost_efficiency_receipt(ops_clean)
    assert len(uris_seen) == 1
    assert "mode=ro&immutable=1" in uris_seen[0]
    assert receipt_clean["budget_ledger"]["reservations"]["total"] == 4
    assert not (ops_clean / "budget_ledger.db-wal").exists()
    assert not (ops_clean / "budget_ledger.db-shm").exists()

    # Case B: WAL-mode DB with active non-empty -wal (and NO -shm in ops_dir).
    ops_wal_src = tmp_path / "ops_wal_src"
    ops_wal_src.mkdir()
    db_wal_src = ops_wal_src / "budget_ledger.db"
    _create_budget_ledger(db_wal_src)
    writer = sqlite3.connect(str(db_wal_src))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            """
            INSERT INTO reservations (
                reservation_id, agent_id, scope_key, window_id,
                estimated_usd, actual_usd, state,
                lease_ttl_s, created_at, expires_at, committed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("r5", "a5", "wave6", "w2", "3.00", "2.50", "COMMITTED", 60.0, 104.0, 164.0, 140.0),
        )
        writer.commit()
        src_wal = ops_wal_src / "budget_ledger.db-wal"
        assert src_wal.is_file() and src_wal.stat().st_size > 0

        # Snapshot db + non-empty -wal WITHOUT -shm to prove ops_dir receives zero new sidecars.
        ops_wal = tmp_path / "ops_wal_ro"
        ops_wal.mkdir()
        (ops_wal / "budget_ledger.db").write_bytes(db_wal_src.read_bytes())
        (ops_wal / "budget_ledger.db-wal").write_bytes(src_wal.read_bytes())
    finally:
        writer.close()

    before_files = {p.name for p in ops_wal.iterdir()}
    assert "budget_ledger.db-shm" not in before_files

    uris_seen.clear()
    receipt_wal = sc.compute_cost_efficiency_receipt(ops_wal)
    after_files = {p.name for p in ops_wal.iterdir()}

    assert after_files == before_files
    assert "budget_ledger.db-shm" not in after_files
    assert len(uris_seen) == 1
    assert "mode=ro" in uris_seen[0]
    assert "immutable=1" not in uris_seen[0]
    assert str(ops_wal.resolve().as_posix()) not in uris_seen[0]
    assert receipt_wal["budget_ledger"]["reservations"]["total"] == 5
    assert receipt_wal["budget_ledger"]["reservations"]["total_actual_usd"] == pytest.approx(3.90)


def test_compact_retired_shifts_orphan_locks_and_subdirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Orphan .lock reporting/cleanup, subdir counting, grace window, and active preservation."""
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    (shifts_dir / "archive").mkdir()
    (shifts_dir / "nested_a").mkdir()
    (shifts_dir / "nested_b").mkdir()

    # Active card + its lock (MUST be preserved)
    _write_json(shifts_dir / "cid-active.json", _active_live_schema_card("cid-active"))
    active_lock = shifts_dir / "cid-active.json.lock"
    active_lock.write_text("active", encoding="utf-8")

    # Retired card + its lock (eligible orphan once retired card is compacted)
    _write_json(
        shifts_dir / "cid-ret.json",
        {"conversation_id": "cid-ret", "retired": True, "retired_utc": "2026-12-20T00:00:00Z"},
    )
    ret_lock = shifts_dir / "cid-ret.json.lock"
    ret_lock.write_text("retired", encoding="utf-8")

    # Fresh missing-target lock (within grace window -> preserved)
    fresh_orphan = shifts_dir / "cid-fresh.json.lock"
    fresh_orphan.write_text("fresh", encoding="utf-8")

    # Old missing-target locks (54 old orphans + 1 retired lock = 55 total -> capped sample of 50)
    old_mtime = datetime.now(timezone.utc).timestamp() - 7200.0
    busy_orphan = shifts_dir / "cid-busy.json.lock"
    busy_orphan.write_text("busy", encoding="utf-8")
    os.utime(busy_orphan, (old_mtime, old_mtime))

    old_orphans: list[Path] = [busy_orphan]
    for idx in range(53):
        p = shifts_dir / f"cid-old-{idx:02d}.json.lock"
        p.write_text("old", encoding="utf-8")
        os.utime(p, (old_mtime, old_mtime))
        old_orphans.append(p)

    # Dry-run: zero mutations, accurate counts, capped sample
    dry_res = sc.compact_retired_shifts(shifts_dir, dry_run=True, lock_grace_seconds=3600.0)
    assert dry_res["subdirs_count"] == 2
    assert dry_res["lock_files_scanned"] == 57
    assert dry_res["orphan_lock_files_count"] == 55
    assert 1 <= len(dry_res["orphan_locks_planned"]) <= 50
    assert len(dry_res["orphan_locks_planned"]) < dry_res["orphan_lock_files_count"]
    assert dry_res["orphan_locks_removed"] == 0
    assert dry_res["orphan_locks_skipped_busy"] == 0
    assert ret_lock.exists()
    assert active_lock.exists()
    assert fresh_orphan.exists()
    assert busy_orphan.exists()

    # Apply: simulate busy lock raising PermissionError on unlink
    real_unlink = Path.unlink

    def _patched_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == busy_orphan:
            raise PermissionError("locked by another process")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _patched_unlink)

    apply_res = sc.compact_retired_shifts(shifts_dir, dry_run=False, lock_grace_seconds=3600.0)
    assert apply_res["subdirs_count"] == 2
    assert apply_res["lock_files_scanned"] == 57
    assert apply_res["orphan_lock_files_count"] == 55
    assert apply_res["orphan_locks_removed"] == 54
    assert apply_res["orphan_locks_skipped_busy"] == 1
    assert active_lock.exists()
    assert fresh_orphan.exists()
    assert busy_orphan.exists()
    assert not ret_lock.exists()
    assert not (shifts_dir / "cid-ret.json").exists()


def test_atomic_write_json_retries_transient_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_atomic_write_json retries transient PermissionError with backoff and unique tmp names."""
    target = tmp_path / "payload.json"
    attempts: list[Path] = []
    sleeps: list[float] = []
    real_replace = os.replace

    def _flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        src_path = Path(src)
        attempts.append(src_path)
        if len(attempts) < 3:
            raise PermissionError("transient AV lock")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _flaky_replace)
    monkeypatch.setattr(sc.time, "sleep", lambda secs: sleeps.append(secs))

    sc._atomic_write_json(target, {"ok": True})
    assert len(attempts) == len(sleeps) + 1
    assert sleeps == [0.01, 0.02]
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}
    # Unique tmp filename includes target name, pid, and 8-hex uuid token
    parts = attempts[0].name.split(".")
    assert parts[-1] == "tmp"
    assert len(parts[-2]) == 8
    int(parts[-2], 16)
    assert parts[-3] == str(os.getpid())

    # Exhaust all 6 attempts -> raises PermissionError and cleans up temp file
    attempts.clear()
    sleeps.clear()

    def _always_fail(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        attempts.append(Path(src))
        raise PermissionError("persistent lock")

    monkeypatch.setattr(os, "replace", _always_fail)
    with pytest.raises(PermissionError):
        sc._atomic_write_json(target, {"ok": False})
    assert len(attempts) == len(sleeps) + 1
    assert sleeps == [0.01, 0.02, 0.04, 0.08, 0.16]
    assert not attempts[-1].exists()
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}


def test_wrapper_scripts_beat_stale_site_packages_module(tmp_path: Path) -> None:
    """scripts/{shift_compactor,sleep_consolidation}.py replace stale fractalpus in sys.modules."""
    for script_name, expected_submod in (
        ("shift_compactor.py", "fractalpus.consolidation.shift_compactor"),
        ("sleep_consolidation.py", "fractalpus.consolidation.sleep_engine"),
    ):
        script_path = REPO_ROOT / "scripts" / script_name
        probe = (
            "import importlib.util, sys, types\n"
            f"fake_file = {str(tmp_path / 'fake_pkg' / '__init__.py')!r}\n"
            "stale = types.ModuleType('fractalpus')\n"
            "stale.__file__ = fake_file\n"
            "stale.__path__ = [fake_file.rsplit('/', 1)[0]]\n"
            "sys.modules['fractalpus'] = stale\n"
            f"spec = importlib.util.spec_from_file_location('wrapper_probe', {str(script_path)!r})\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(mod)\n"
            "loaded_pkg = sys.modules['fractalpus']\n"
            f"loaded_sub = sys.modules[{expected_submod!r}]\n"
            "assert loaded_pkg is not stale\n"
            f"assert {str((REPO_ROOT / 'fractalpus').resolve()).lower()!r} in loaded_pkg.__file__.lower()\n"
            f"assert {str((REPO_ROOT / 'fractalpus' / 'consolidation').resolve()).lower()!r} in loaded_sub.__file__.lower()\n"
            "print('OK', loaded_sub.__file__)\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = ""
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert proc.returncode == 0, f"{script_name} failed:\nSTDOUT={proc.stdout}\nSTDERR={proc.stderr}"
        assert proc.stdout.startswith("OK ")
