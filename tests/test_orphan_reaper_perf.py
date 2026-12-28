"""Performance & correctness tests for publish_cs_endpoint and orphan_reaper (#3865)."""
from __future__ import annotations

import json
import pathlib
import threading
import time
import types
from unittest.mock import patch

from fractalpus.bus import reap_orphans
from fractalpus.bus_cells import _cs_endpoint_store


def _make_card(
    cid: str,
    *,
    level: str = "L3",
    parent_cid: str = "",
    status: str = "retired",
    retired: bool = True,
    archived: bool = True,
    active: bool = False,
    pinned: bool = False,
    ts: str = "2025-01-01T00:00:00Z",
) -> dict:
    return {
        "conversation_id": cid,
        "slot": f"slot-{cid}",
        "level": level,
        "parent_conversation_id": parent_cid,
        "status": status,
        "retired": retired,
        "archived": archived,
        "active": active,
        "pinned": pinned,
        "retired_utc": ts if retired else "",
        "archived_utc": ts if archived else "",
        "updated_utc": ts,
        "launch_utc": ts,
    }


def _seed_shift_dir(target: pathlib.Path, count: int, *, retired: bool = True, prefix: str = "card") -> None:
    target.mkdir(parents=True, exist_ok=True)
    for idx in range(count):
        cid = f"{prefix}-{idx:04d}"
        card = _make_card(
            cid,
            level="L3",
            status="retired" if retired else "running",
            retired=retired,
            archived=retired,
            active=not retired,
        )
        (target / f"{cid}.json").write_text(json.dumps(card), encoding="utf-8")


def _make_fake_org_bus(live_states: dict[str, str], *, pinned_cids: set[str] | None = None):
    pinned = pinned_cids or set()
    archived_calls: list[tuple[str, bool, bool]] = []

    def call_cs(method: str, payload: dict, **kwargs):
        _ = kwargs
        if method == "ListConversations":
            return {
                "conversations": [
                    {
                        "conversationId": cid,
                        "state": {"runState": f"RUN_STATE_{st}"},
                        "annotations": {"pinned": cid in pinned},
                    }
                    for cid, st in live_states.items()
                ]
            }
        if method == "GetConversation":
            cid = str(payload.get("conversationId") or "")
            st = live_states.get(cid, "IDLE")
            return {
                "conversation": {
                    "conversationId": cid,
                    "state": {"runState": f"RUN_STATE_{st}"},
                    "annotations": {"pinned": cid in pinned},
                }
            }
        return {}

    def apply_pin(cid: str, *, pinned: bool = False, archived: bool = True):
        archived_calls.append((cid, pinned, archived))
        return True

    bus = types.SimpleNamespace(
        call_cs=call_cs,
        _apply_conversation_pin=apply_pin,
        archived_calls=archived_calls,
    )
    return bus


def test_publish_cs_endpoint_memoizes_and_updates_on_change(tmp_path: pathlib.Path) -> None:
    _cs_endpoint_store.clear_published_endpoint_cache()
    ops_dir = tmp_path / ".ops"
    ep_path = ops_dir / ".cs_endpoint.json"
    write_count = 0
    lock_count = 0
    orig_write = _cs_endpoint_store._atomic_write_json
    orig_lock = _cs_endpoint_store._manifest_file_lock

    def counting_write(path, payload):
        nonlocal write_count
        write_count += 1
        return orig_write(path, payload)

    def counting_lock(path, *args, **kwargs):
        nonlocal lock_count
        lock_count += 1
        return orig_lock(path, *args, **kwargs)

    with (
        patch.object(_cs_endpoint_store, "_atomic_write_json", side_effect=counting_write),
        patch.object(_cs_endpoint_store, "_manifest_file_lock", side_effect=counting_lock),
    ):
        results = [
            _cs_endpoint_store.publish_cs_endpoint("127.0.0.1:12345", "tok-alpha", ops_dir=ops_dir)
            for _ in range(35)
        ]
        assert results[0] is True
        assert not any(results[1:])
        assert write_count == 1
        assert lock_count == 1

        data = json.loads(ep_path.read_text(encoding="utf-8"))
        assert set(data.keys()) == {"address", "token", "updated_epoch", "updated_utc"}
        assert data["address"] == "127.0.0.1:12345"
        assert data["token"] == "tok-alpha"

        # Changing endpoint MUST atomically update disk and keep exact wire format.
        changed = _cs_endpoint_store.publish_cs_endpoint("127.0.0.1:54321", "tok-beta", ops_dir=ops_dir)
        assert changed is True
        assert write_count == 2
        assert lock_count == 2

        updated = json.loads(ep_path.read_text(encoding="utf-8"))
        assert set(updated.keys()) == {"address", "token", "updated_epoch", "updated_utc"}
        assert updated["address"] == "127.0.0.1:54321"
        assert updated["token"] == "tok-beta"


def test_publish_cs_endpoint_concurrent_calls_write_once(tmp_path: pathlib.Path) -> None:
    _cs_endpoint_store.clear_published_endpoint_cache()
    ops_dir = tmp_path / ".ops"
    write_count = 0
    write_lock = threading.Lock()
    orig_write = _cs_endpoint_store._atomic_write_json

    def counting_write(path, payload):
        nonlocal write_count
        with write_lock:
            write_count += 1
        return orig_write(path, payload)

    barrier = threading.Barrier(8)
    outcomes: list[bool] = []
    outcomes_lock = threading.Lock()

    def worker():
        barrier.wait()
        res = _cs_endpoint_store.publish_cs_endpoint("127.0.0.1:9999", "tok-conc", ops_dir=ops_dir)
        with outcomes_lock:
            outcomes.append(res)

    with patch.object(_cs_endpoint_store, "_atomic_write_json", side_effect=counting_write):
        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    assert write_count == 1
    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 7


def test_sweep_orphans_2000_legacy_root_cards_perf(tmp_path: pathlib.Path) -> None:
    reap_orphans.clear_shift_card_cache()
    shifts_dir = tmp_path / ".ops" / "shifts"
    _seed_shift_dir(shifts_dir, 1980, retired=True, prefix="ret")
    _seed_shift_dir(shifts_dir, 20, retired=False, prefix="act")

    live = {f"act-{idx:04d}": "RUNNING" for idx in range(20)}
    bus = _make_fake_org_bus(live)

    t0 = time.perf_counter()
    cold_res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        dry_run=True,
        include_workspace_sweep=False,
        org_bus_mod=bus,
    )
    cold_ms = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    warm_res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        dry_run=True,
        include_workspace_sweep=False,
        org_bus_mod=bus,
    )
    warm_ms = (time.perf_counter() - t1) * 1000.0

    print(f"legacy_2000 cold_ms={cold_ms:.2f}ms warm_ms={warm_ms:.2f}ms")
    assert cold_res["ok"] is True
    assert cold_res["scanned"] == 2000
    assert warm_res["ok"] is True
    assert warm_res["scanned"] == 2000
    assert warm_ms < 200.0


def test_sweep_orphans_active_subdir_scans_only_active(tmp_path: pathlib.Path) -> None:
    reap_orphans.clear_shift_card_cache()
    shifts_dir = tmp_path / ".ops" / "shifts"
    active_dir = shifts_dir / "active"
    _seed_shift_dir(shifts_dir, 2000, retired=True, prefix="legacy")
    _seed_shift_dir(active_dir, 20, retired=False, prefix="act")

    live = {f"act-{idx:04d}": "RUNNING" for idx in range(20)}
    bus = _make_fake_org_bus(live)

    # Prime cache once, then measure warm pass.
    reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        dry_run=True,
        include_workspace_sweep=False,
        org_bus_mod=bus,
    )

    t0 = time.perf_counter()
    res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        dry_run=True,
        include_workspace_sweep=False,
        org_bus_mod=bus,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    print(f"active_20_of_2020 elapsed_ms={elapsed_ms:.2f}ms scanned={res['scanned']}")
    assert res["ok"] is True
    assert res["scanned"] == 20
    assert elapsed_ms < 20.0


def test_sweep_orphans_reaps_orphan_in_active_dir_and_protects_running(tmp_path: pathlib.Path) -> None:
    reap_orphans.clear_shift_card_cache()
    shifts_dir = tmp_path / ".ops" / "shifts"
    active_dir = shifts_dir / "active"
    active_dir.mkdir(parents=True, exist_ok=True)

    # Retired parent (older than rotation grace window).
    parent_card = _make_card(
        "parent-ret",
        level="L1",
        status="retired",
        retired=True,
        archived=False,
        active=False,
        ts="2025-01-01T00:00:00Z",
    )
    # Orphan child whose parent is retired; child itself is IDLE.
    orphan_card = _make_card(
        "child-orphan",
        level="L3",
        parent_cid="parent-ret",
        status="active",
        retired=False,
        archived=False,
        active=True,
        ts="2025-01-01T00:00:00Z",
    )
    # Running worker whose parent is retired MUST survive.
    running_card = _make_card(
        "child-running",
        level="L3",
        parent_cid="parent-ret",
        status="active",
        retired=False,
        archived=False,
        active=True,
        ts="2025-01-01T00:00:00Z",
    )
    # Pinned L0 coordinator MUST survive.
    l0_card = _make_card(
        "coord-l0",
        level="L0",
        status="active",
        retired=False,
        archived=False,
        active=True,
        pinned=True,
        ts="2025-01-01T00:00:00Z",
    )

    for c in (parent_card, orphan_card, running_card, l0_card):
        (active_dir / f"{c['conversation_id']}.json").write_text(json.dumps(c), encoding="utf-8")

    bus = _make_fake_org_bus(
        {
            "parent-ret": "IDLE",
            "child-orphan": "IDLE",
            "child-running": "RUNNING",
            "coord-l0": "IDLE",
        },
        pinned_cids={"coord-l0"},
    )

    res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        dry_run=False,
        include_workspace_sweep=False,
        org_bus_mod=bus,
    )

    reaped_cids = {item["conversation_id"] for item in res["reaped"]}
    assert "child-orphan" in reaped_cids
    assert "child-running" not in reaped_cids
    assert "coord-l0" not in reaped_cids
    assert "child-running" in res["skipped_running"]
    assert res["scanned"] == 4

    stamped_orphan = json.loads((active_dir / "child-orphan.json").read_text(encoding="utf-8"))
    assert stamped_orphan["retired"] is True
    assert stamped_orphan["archived"] is True
    assert stamped_orphan["status"] == "retired"
