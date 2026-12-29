"""Behavioral tests for Gen-2 Shift 3 R3 cures:
1. Windows transient PermissionError / WinError 5/32 retry in airgap.safe_write_json
   (with concurrent-writer staleness guard so retries never silently overwrite newer writes)
2. Dynamic CPU-scaled worker sizing in status_reader (no hardcoded 16 cap)
   with RuntimeError thread-exhaustion serial fallback
3. Pricing SSOT binding in jev_cells.transport_retry from fractalpus.budget.ledger
"""

from __future__ import annotations

import concurrent.futures
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock

import pytest

from fractalpus.smartscripts_hunter import airgap
from fractalpus import status_reader


def test_safe_write_json_retries_transient_permission_error_and_succeeds(tmp_path: Path) -> None:
    target = tmp_path / "composable_registry.json"
    real_replace = os.replace
    attempts = {"count": 0}
    sleeps: list[float] = []

    def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        attempts["count"] += 1
        if attempts["count"] <= 2:
            err = PermissionError(errno.EACCES, "Access is denied", str(src), 5, str(dst))
            raise err
        real_replace(src, dst)

    with (
        mock.patch.object(airgap.os, "replace", side_effect=flaky_replace),
        mock.patch.object(airgap.time, "sleep", side_effect=sleeps.append),
    ):
        written_path, redacted = airgap.safe_write_json(target, {"ok": True}, repo_root=tmp_path)

    assert written_path == target.resolve()
    assert redacted == 0
    assert attempts["count"] == 3
    assert len(sleeps) == 2
    assert sleeps[1] > sleeps[0] > 0
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}
    assert list(tmp_path.glob(".tmp-*.json")) == []


def test_safe_write_json_does_not_overwrite_concurrent_writer_during_retry(tmp_path: Path) -> None:
    target = tmp_path / "composable_registry.json"
    target.write_text('{"entries": []}\n', encoding="utf-8")
    real_replace = os.replace
    attempts = {"count": 0}

    def concurrent_write_on_sleep(_delay: float) -> None:
        # Simulate Writer B completing a newer write while Writer A sleeps.
        target.write_text('{"entries": ["B"]}\n', encoding="utf-8")

    def fail_only_first_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise PermissionError(errno.EACCES, "Access is denied", str(src), 5, str(dst))
        real_replace(src, dst)

    with (
        mock.patch.object(airgap.os, "replace", side_effect=fail_only_first_replace),
        mock.patch.object(airgap.time, "sleep", side_effect=concurrent_write_on_sleep),
    ):
        with pytest.raises(PermissionError):
            airgap.safe_write_json(target, {"entries": ["A"]}, repo_root=tmp_path)

    assert attempts["count"] == 1
    assert json.loads(target.read_text(encoding="utf-8")) == {"entries": ["B"]}
    assert list(tmp_path.glob(".tmp-*.json")) == []


def test_safe_write_json_cleans_up_tmp_file_on_persistent_permission_error(tmp_path: Path) -> None:
    target = tmp_path / "composable_registry.json"
    attempts = {"count": 0}

    def always_fail(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        attempts["count"] += 1
        raise PermissionError(errno.EACCES, "Access is denied", str(src), 5, str(dst))

    with (
        mock.patch.object(airgap.os, "replace", side_effect=always_fail),
        mock.patch.object(airgap.time, "sleep"),
    ):
        with pytest.raises(PermissionError):
            airgap.safe_write_json(target, {"ok": False}, repo_root=tmp_path)

    assert attempts["count"] == airgap._REPLACE_MAX_ATTEMPTS
    assert not target.exists()
    assert list(tmp_path.glob(".tmp-*.json")) == []


def test_status_reader_workers_scale_dynamically_without_hardcoded_16_cap() -> None:
    with mock.patch.object(status_reader.os, "cpu_count", return_value=12):
        assert status_reader._compute_status_reader_workers(40) == 40
        assert status_reader._compute_status_reader_workers(64) == 48

    with mock.patch.object(status_reader.os, "cpu_count", return_value=2):
        assert status_reader._compute_status_reader_workers(20) == 8
        assert status_reader._compute_status_reader_workers(5) == 5

    with mock.patch.object(status_reader.os, "cpu_count", return_value=None):
        assert status_reader._compute_status_reader_workers(1) == 1
        assert status_reader._compute_status_reader_workers(10) == 10


def test_status_reader_recovers_from_thread_creation_failure(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)
    for idx in range(status_reader.THREADPOOL_MIN_FILES):
        (shifts_dir / f"shift_{idx:03d}.json").write_text(
            json.dumps({"status": "done", "shift_id": f"s-{idx}"}),
            encoding="utf-8",
        )

    submitted = {"count": 0}

    class FailingThreadPoolExecutor(concurrent.futures.ThreadPoolExecutor):
        def submit(self, fn, /, *args, **kwargs):  # type: ignore[override]
            submitted["count"] += 1
            raise RuntimeError("can't start new thread")

    with mock.patch.object(concurrent.futures, "ThreadPoolExecutor", FailingThreadPoolExecutor):
        view = status_reader.read_status(
            tmp_path,
            ops_dir=ops_dir,
            shifts_dir=shifts_dir,
            include_telemetry=False,
        )

    assert submitted["count"] >= 1
    assert view["schema_version"] == status_reader.SCHEMA_VERSION
    assert view["progress"]["total"] == status_reader.THREADPOOL_MIN_FILES
    assert view["progress"]["done"] == status_reader.THREADPOOL_MIN_FILES


def test_transport_retry_pricing_caps_follow_budget_ledger_ssot() -> None:
    script = (
        "import importlib; "
        "from fractalpus.budget import ledger as bl; "
        "bl.DEFAULT_DOGFOOD_RUN_CAP_USD = 0.123; "
        "bl.DEFAULT_DAILY_JEV_CAP_USD = 9.876; "
        "from fractalpus.jev_cells import transport_retry as tr; "
        "assert tr.DEFAULT_DOGFOOD_RUN_CAP_USD == 0.123, tr.DEFAULT_DOGFOOD_RUN_CAP_USD; "
        "assert tr.DEFAULT_DAILY_JEV_CAP_USD == 9.876, tr.DEFAULT_DAILY_JEV_CAP_USD"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_gen3_registry_two_concurrent_updates_preserve_both_entries_under_transient_replace_error(
    tmp_path: Path,
) -> None:
    from fractalpus.smartscripts_hunter.compiler import compile_cluster_to_dag
    from fractalpus.smartscripts_hunter.graduation import graduate_smartscript

    art_a = compile_cluster_to_dag(
        {"cluster_id": "tool-a", "name": "Tool A", "steps": ["echo a"]},
        repo_root=tmp_path,
    )
    art_b = compile_cluster_to_dag(
        {"cluster_id": "tool-b", "name": "Tool B", "steps": ["echo b"]},
        repo_root=tmp_path,
    )

    grad_b = graduate_smartscript(art_b, repo_root=tmp_path)
    assert grad_b["ok"] is True

    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise PermissionError(errno.EACCES, "Access is denied", str(src), 5, str(dst))
        real_replace(src, dst)

    with (
        mock.patch.object(airgap.os, "replace", side_effect=flaky_replace),
        mock.patch.object(airgap.time, "sleep"),
    ):
        grad_a = graduate_smartscript(art_a, repo_root=tmp_path)

    assert grad_a["ok"] is True
    reg_path = tmp_path / ".ops" / "smartscripts" / "registry.json"
    registry = json.loads(reg_path.read_text(encoding="utf-8"))
    assert "tool-a" in registry["packs"]
    assert "tool-b" in registry["packs"]
    assert attempts["count"] >= 2
