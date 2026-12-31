"""Contract tests for unified idempotent lock_path_for() and Windows os.replace() retry."""
from __future__ import annotations

import json
import os
import pathlib

import pytest

from fractalpus.bus_cells._shared import _manifest_file_lock
from fractalpus.bus_cells._shared import lock_path_for as bus_lock_path_for
from fractalpus.bus_cells._shared import replace_with_retry as bus_replace_with_retry
from hooks._hook_envelope import atomic_write_json
from hooks._hook_envelope import lock_path_for as hook_lock_path_for
from hooks._hook_envelope import replace_with_retry as hook_replace_with_retry


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("capability_ledger.jsonl", ".capability_ledger.jsonl.lock"),
        (".capability_ledger.jsonl.lock", ".capability_ledger.jsonl.lock"),
        ("capability_ledger.jsonl.lock.lock", ".capability_ledger.jsonl.lock"),
        (".cs_endpoint.json", ".cs_endpoint.json.lock"),
        (".cs_endpoint.json.lock", ".cs_endpoint.json.lock"),
        (".abc123.inbox.lock", ".abc123.inbox.lock"),
        (".abc123.inbox.lock.lock", ".abc123.inbox.lock"),
        ("DONE.json", ".DONE.json.lock"),
        ("DONE.json.lock", ".DONE.json.lock"),
    ],
)
def test_lock_path_for_idempotent_and_no_double_lock(
    tmp_path: pathlib.Path,
    name: str,
    expected: str,
) -> None:
    target = tmp_path / name
    bus_once = bus_lock_path_for(target)
    bus_twice = bus_lock_path_for(bus_once)
    hook_once = hook_lock_path_for(target)
    hook_twice = hook_lock_path_for(hook_once)

    assert bus_once.name == expected
    assert bus_twice == bus_once
    assert hook_once == bus_once
    assert hook_twice == hook_once
    assert not bus_once.name.endswith(".lock.lock")


def test_manifest_file_lock_does_not_create_double_lock_file(tmp_path: pathlib.Path) -> None:
    prelocked = tmp_path / ".sample.inbox.lock"
    with _manifest_file_lock(prelocked):
        assert prelocked.exists()
    assert not (tmp_path / "..sample.inbox.lock.lock").exists()
    assert not (tmp_path / ".sample.inbox.lock.lock").exists()


@pytest.mark.parametrize("retry_fn", [bus_replace_with_retry, hook_replace_with_retry])
def test_replace_with_retry_recovers_from_transient_permission_error(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    retry_fn,
) -> None:
    src = tmp_path / "src.tmp"
    dst = tmp_path / "dst.json"
    src.write_text('{"ok": true}\n', encoding="utf-8")

    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(a, b) -> None:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise PermissionError(13, "sharing violation")
        real_replace(a, b)

    monkeypatch.setattr(os, "replace", flaky_replace)
    retry_fn(src, dst, max_attempts=5, base_delay_s=0.001)

    assert attempts["count"] == 3
    assert json.loads(dst.read_text(encoding="utf-8")) == {"ok": True}
    assert not src.exists()


@pytest.mark.parametrize("retry_fn", [bus_replace_with_retry, hook_replace_with_retry])
def test_replace_with_retry_propagates_after_max_attempts(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    retry_fn,
) -> None:
    src = tmp_path / "src.tmp"
    dst = tmp_path / "dst.json"
    src.write_text("{}", encoding="utf-8")

    attempts = {"count": 0}

    def always_locked(a, b) -> None:
        attempts["count"] += 1
        raise PermissionError(13, "locked")

    monkeypatch.setattr(os, "replace", always_locked)
    with pytest.raises(PermissionError):
        retry_fn(src, dst, max_attempts=3, base_delay_s=0.001)

    assert attempts["count"] == 3


def test_atomic_write_json_retries_transient_replace_error(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dst = tmp_path / "state.json"
    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(a, b) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError(13, "busy")
        real_replace(a, b)

    monkeypatch.setattr(os, "replace", flaky_replace)
    atomic_write_json(dst, {"version": 1})

    assert calls["n"] == 2
    assert json.loads(dst.read_text(encoding="utf-8")) == {"version": 1}
