"""P0 regression tests for lock-free atomic `.cs_endpoint.json` publishing (#6743)."""

from __future__ import annotations

import concurrent.futures
import json
import os
import pathlib
import time
from unittest import mock

from fractalpus.bus_cells import _cs_endpoint_store as store
from fractalpus.bus_cells import conversation_create_cell as create_cell


def test_publish_cs_endpoint_lock_free_with_stale_lock(tmp_path: pathlib.Path) -> None:
    """Stale `.cs_endpoint.json.lock` must never block or hang publish_cs_endpoint."""
    store.clear_published_endpoint_cache()
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    stale_lock = ops_dir / ".cs_endpoint.json.lock"
    stale_lock.write_text("stale-pid-99999", encoding="utf-8")

    t0 = time.monotonic()
    changed = store.publish_cs_endpoint("127.0.0.1:41001", "tok-alpha", ops_dir=ops_dir)
    elapsed = time.monotonic() - t0

    assert changed is True
    assert elapsed < 2.0
    ep = ops_dir / ".cs_endpoint.json"
    data = json.loads(ep.read_text(encoding="utf-8"))
    assert data["address"] == "127.0.0.1:41001"
    assert data["token"] == "tok-alpha"
    assert not list(ops_dir.glob("*.tmp"))


def test_publish_cs_endpoint_concurrent_threads_no_lock_file(tmp_path: pathlib.Path) -> None:
    """Concurrent threads publishing endpoints succeed with zero `.lock` or leftover `.tmp` files."""
    store.clear_published_endpoint_cache()
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()

    def _worker(i: int) -> bool:
        return store.publish_cs_endpoint(
            f"127.0.0.1:{42000 + i}",
            f"tok-{i}",
            ops_dir=ops_dir,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, range(32)))

    assert any(results)
    ep = ops_dir / ".cs_endpoint.json"
    assert ep.is_file()
    data = json.loads(ep.read_text(encoding="utf-8"))
    assert data["address"].startswith("127.0.0.1:420")
    assert data["token"].startswith("tok-")
    assert not list(ops_dir.glob("*.lock"))
    assert not list(ops_dir.glob("*.tmp"))


def test_publish_cs_endpoint_refreshes_on_address_or_token_change(tmp_path: pathlib.Path) -> None:
    """Port/address/token changes refresh `.cs_endpoint.json` immediately."""
    store.clear_published_endpoint_cache()
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()

    assert store.publish_cs_endpoint("127.0.0.1:50001", "tok-1", ops_dir=ops_dir) is True
    assert store.publish_cs_endpoint("127.0.0.1:50001", "tok-1", ops_dir=ops_dir) is False
    # Port/address change
    assert store.publish_cs_endpoint("127.0.0.1:50002", "tok-1", ops_dir=ops_dir) is True
    assert store.load_fresh_cs_endpoint(ops_dir=ops_dir) == ("127.0.0.1:50002", "tok-1")
    # Token change
    assert store.publish_cs_endpoint("127.0.0.1:50002", "tok-2", ops_dir=ops_dir) is True
    assert store.load_fresh_cs_endpoint(ops_dir=ops_dir) == ("127.0.0.1:50002", "tok-2")


def test_publish_cs_endpoint_cleans_tmp_and_returns_false_on_replace_failure(
    tmp_path: pathlib.Path,
) -> None:
    """Unrecoverable os.replace error cleans temp file and returns False without throwing."""
    store.clear_published_endpoint_cache()
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()

    with mock.patch.object(os, "replace", side_effect=PermissionError("locked by reader")):
        ok = store.publish_cs_endpoint("127.0.0.1:51000", "tok-fail", ops_dir=ops_dir)

    assert ok is False
    assert not list(ops_dir.glob("*.tmp"))
    assert not list(ops_dir.glob("*.lock"))


def test_publish_cs_endpoint_retries_transient_permission_error(tmp_path: pathlib.Path) -> None:
    """Transient Windows sharing violation on os.replace succeeds on bounded retry."""
    store.clear_published_endpoint_cache()
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    real_replace = os.replace
    calls = 0

    def _flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise PermissionError("transient sharing violation")
        real_replace(src, dst)

    with mock.patch.object(os, "replace", side_effect=_flaky_replace):
        ok = store.publish_cs_endpoint("127.0.0.1:52000", "tok-retry", ops_dir=ops_dir)

    assert ok is True
    assert calls == 3
    assert store.load_fresh_cs_endpoint(ops_dir=ops_dir) == ("127.0.0.1:52000", "tok-retry")


def test_create_conversation_does_not_call_blocking_publish_on_create_path() -> None:
    """conversation_create_cell has no blocking publish_cs_endpoint dependency."""
    src_path = pathlib.Path(create_cell.__file__)
    text = src_path.read_text(encoding="utf-8")
    assert "publish_cs_endpoint" not in text
    assert "_manifest_file_lock" not in text
