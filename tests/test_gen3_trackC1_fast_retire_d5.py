"""Behavioral tests for Track C1 fast-retire & O(1) lease/card archival."""
from __future__ import annotations

import json
import pathlib
import time
from typing import Any

import pytest

from fractalpus.bus.retire import (
    _archive_retired_card_files,
    fast_retire_conversation,
    normalize_loopback_address,
)
from fractalpus.bus.self_cleaning_lease import LeaseManager
from scripts.bench_fast_spawn_live_rpc_50 import run_benchmark_with_hooks


def _write_json(path: pathlib.Path, payload: dict[str, Any]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _read_json(path: pathlib.Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_archive_retired_card_files_is_o1_with_2000_archived_cards(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    active_dir = shifts_dir / "active"
    archive_dir = shifts_dir / "archive"
    active_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)

    # Seed 2,100 dummy archived JSON cards to catch accidental O(N) directory scans.
    for i in range(2100):
        (archive_dir / f"dummy-{i:04d}.json").write_text("{}", encoding="utf-8")

    active_card = _write_json(
        active_dir / "cid-target.json",
        {"conversation_id": "cid-target", "status": "active", "title": "Target"},
    )
    legacy_card = _write_json(
        shifts_dir / "cid-legacy.json",
        {"conversation_id": "cid-legacy", "status": "active", "title": "Legacy"},
    )

    glob_calls: list[str] = []
    real_glob = pathlib.Path.glob
    real_rglob = pathlib.Path.rglob

    def _spy_glob(self: pathlib.Path, pattern: str):
        glob_calls.append(f"glob:{self}:{pattern}")
        return real_glob(self, pattern)

    def _spy_rglob(self: pathlib.Path, pattern: str):
        glob_calls.append(f"rglob:{self}:{pattern}")
        return real_rglob(self, pattern)

    monkeypatch.setattr(pathlib.Path, "glob", _spy_glob)
    monkeypatch.setattr(pathlib.Path, "rglob", _spy_rglob)

    t0 = time.perf_counter()
    moved = _archive_retired_card_files(
        shifts_dir,
        ["cid-target", "cid-legacy"],
        ops_dir=ops_dir,
    )
    elapsed_s = time.perf_counter() - t0

    assert glob_calls == [], f"Expected O(1) archive without glob/rglob, saw: {glob_calls}"
    assert elapsed_s < 0.5, f"Expected <0.5s archive time, took {elapsed_s:.4f}s"
    assert len(moved) == 2

    assert not active_card.exists()
    assert not legacy_card.exists()

    for cid in ("cid-target", "cid-legacy"):
        archived_path = archive_dir / f"{cid}.json"
        assert archived_path.is_file()
        data = _read_json(archived_path)
        assert data["status"] == "retired"
        assert data["retired"] is True
        assert data["active"] is False

    assert not (ops_dir / "leases" / ".lease.lock").exists()


def test_lease_manager_has_active_lease_without_lock(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    mgr = LeaseManager(ops_dir)
    lock_file = ops_dir / "leases" / ".lease.lock"

    assert mgr.has_active_lease("cid-none") is False
    assert lock_file.exists() is False

    mgr.acquire_lease("cid-live")
    assert mgr.has_active_lease("cid-live") is True

    mgr.release_lease("cid-live", cascade=False)
    assert mgr.has_active_lease("cid-live") is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("localhost:65470", "127.0.0.1:65470"),
        ("LOCALHOST:8080", "127.0.0.1:8080"),
        ("http://localhost:65470", "http://127.0.0.1:65470"),
        ("127.0.0.1:65470", "127.0.0.1:65470"),
        ("example.com:443", "example.com:443"),
        ("[::1]:65470", "[::1]:65470"),
    ],
)
def test_normalize_loopback_address_variants(raw: str, expected: str) -> None:
    assert normalize_loopback_address(raw) == expected


def test_fast_retire_conversation_skips_get_when_metadata_provided(
    tmp_path: pathlib.Path,
) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    active_card = _write_json(
        shifts_dir / "active" / "cid-fast-1.json",
        {"conversation_id": "cid-fast-1", "status": "active", "title": "Probe 1"},
    )
    calls: list[tuple[str, dict[str, Any]]] = []

    def _recorder(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((method, payload))
        return {}

    result = fast_retire_conversation(
        "cid-fast-1",
        title="Probe 1",
        tags=["bench"],
        shifts_dir=shifts_dir,
        call_cs_fn=_recorder,
    )

    assert [m for m, _ in calls] == ["UpdateConversation"]
    _, update_payload = calls[0]
    assert update_payload["conversationId"] == "cid-fast-1"
    ann = update_payload["annotations"]
    assert ann["pinned"] is False
    assert ann["archived"] is True
    assert ann["title"] == "[SHIFT-ENDED] Probe 1"
    assert "bench" in ann["tags"]
    assert "shift-ended" in ann["tags"]

    assert result["archived"] is True
    assert result["new_title"] == "[SHIFT-ENDED] Probe 1"
    assert not active_card.exists()
    archived_card = shifts_dir / "archive" / "cid-fast-1.json"
    assert archived_card.is_file()
    archived_data = _read_json(archived_card)
    assert archived_data["status"] == "retired"
    assert archived_data["archived"] is True


def test_fast_retire_conversation_fetches_when_metadata_omitted(
    tmp_path: pathlib.Path,
) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    calls: list[tuple[str, dict[str, Any]]] = []

    def _recorder(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((method, payload))
        if method == "GetConversation":
            return {
                "conversation": {
                    "id": "cid-fast-2",
                    "annotations": {
                        "title": "Existing Worker",
                        "tags": ["existing-tag", "l3"],
                    },
                }
            }
        return {}

    result = fast_retire_conversation(
        "cid-fast-2",
        shifts_dir=shifts_dir,
        call_cs_fn=_recorder,
    )

    assert [m for m, _ in calls] == ["GetConversation", "UpdateConversation"]
    _, update_payload = calls[1]
    ann = update_payload["annotations"]
    assert ann["pinned"] is False
    assert ann["archived"] is True
    assert ann["title"] == "[SHIFT-ENDED] Existing Worker"
    assert ann["tags"] == ["existing-tag", "l3", "shift-ended"]
    assert result["new_title"] == "[SHIFT-ENDED] Existing Worker"


def test_recursive_retire_still_retires_children(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    parent_card = _write_json(
        shifts_dir / "active" / "cid-parent.json",
        {"conversation_id": "cid-parent", "status": "active", "title": "Parent"},
    )
    child_card = _write_json(
        shifts_dir / "active" / "cid-child.json",
        {
            "conversation_id": "cid-child",
            "parent_conversation_id": "cid-parent",
            "status": "active",
            "title": "Child",
        },
    )

    retired_order: list[str] = []
    mgr = LeaseManager(
        ops_dir,
        shifts_dir=shifts_dir,
        retire_callback=lambda cid: retired_order.append(cid),
    )
    mgr.acquire_lease("cid-parent")
    mgr.acquire_lease("cid-child", parent_cid="cid-parent")

    receipt = mgr.release_lease("cid-parent", cascade=True)

    assert retired_order == ["cid-child", "cid-parent"]
    assert receipt["retired_order"] == ["cid-child", "cid-parent"]
    assert receipt["errors"] == []
    assert not parent_card.exists()
    assert not child_card.exists()
    assert (shifts_dir / "archive" / "cid-child.json").is_file()
    assert (shifts_dir / "archive" / "cid-parent.json").is_file()
    assert mgr.has_active_lease("cid-child") is False
    assert mgr.has_active_lease("cid-parent") is False


@pytest.mark.parametrize("mode", ["live-rpc", "fast-spawn"])
def test_bench_live_rpc_and_fast_spawn_receipt_and_gate(mode: str) -> None:
    def _spawn(idx: int) -> str:
        return f"cid-{mode}-{idx:02d}"

    def _retire(cid: str, *, archive: bool = True, recursive: bool = False) -> dict[str, Any]:
        return {"cid": cid, "archived": archive, "recursive": recursive}

    pass_receipt = run_benchmark_with_hooks(
        count=3,
        concurrency=1,
        mode=mode,
        p95_gate_sec=3.0,
        spawn_fn=_spawn,
        retire_fn=_retire,
    )
    assert pass_receipt["mode"] == mode
    assert pass_receipt["leak_count"] == 0
    assert pass_receipt["error_count"] == 0
    assert pass_receipt["gate_threshold_s"] == 3.0
    for key in ("spawn_p95_s", "retire_p95_s", "p95_s"):
        assert key in pass_receipt
        assert isinstance(pass_receipt[key], float)
        assert pass_receipt[key] >= 0.0
    assert pass_receipt["gate_verdict"] == "PASS"

    fail_receipt = run_benchmark_with_hooks(
        count=2,
        concurrency=1,
        mode=mode,
        p95_gate_sec=0.0,
        spawn_fn=_spawn,
        retire_fn=_retire,
    )
    assert fail_receipt["mode"] == mode
    assert fail_receipt["leak_count"] == 0
    assert fail_receipt["gate_threshold_s"] == 0.0
    assert fail_receipt["gate_verdict"] == "FAIL"
