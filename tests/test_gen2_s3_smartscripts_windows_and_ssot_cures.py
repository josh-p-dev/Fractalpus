"""Behavioral tests for Gen-2 Shift 3 R3 cures:
1. Windows transient PermissionError / WinError 5/32 retry in airgap.safe_write_json
2. Dynamic CPU-scaled worker sizing in status_reader (no hardcoded 16 cap)
3. Pricing SSOT binding in jev_cells.transport_retry from fractalpus.budget.ledger
"""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
from unittest import mock

import pytest

from fractalpus.budget import ledger as budget_ledger
from fractalpus.jev_cells import transport_retry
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


def test_transport_retry_pricing_caps_match_budget_ledger_ssot() -> None:
    assert transport_retry.DEFAULT_DOGFOOD_RUN_CAP_USD == budget_ledger.DEFAULT_DOGFOOD_RUN_CAP_USD
    assert transport_retry.DEFAULT_DAILY_JEV_CAP_USD == budget_ledger.DEFAULT_DAILY_JEV_CAP_USD
