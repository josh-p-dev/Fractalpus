"""Edge-case and fail-closed hardening tests for fractalpus.bus.finish and fractalpus.bus.status."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus import finish, status


def _valid_done_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": "pr_ready",
        "issue": 6442,
        "pr_number": 6500,
        "pr_url": "https://github.com/josh-p-dev/Fractalpus/pull/6500",
        "commit_sha": "a5259a44",
        "gh_issue_updated": True,
        "completed_at_utc": "2026-12-31T14:46:29Z",
    }
    payload.update(overrides)
    return payload


class TestBusFinishValidation:
    def test_valid_payload_passes(self) -> None:
        assert finish.validate_done_payload(_valid_done_payload()) == []

    def test_non_mapping_payload_fails_closed(self) -> None:
        errors = finish.validate_done_payload(["not", "a", "mapping"])  # type: ignore[arg-type]
        assert errors == ["payload must be a mapping/object"]

    @pytest.mark.parametrize(
        "timestamp",
        [
            "2026-12-31T14:46:29Z",
            "2026-12-31T14:46:29z",
            "2026-12-31T14:46:29+00:00",
            "2026-12-31T14:46:29-00:00",
        ],
    )
    def test_iso_utc_accepts_zero_offset(self, timestamp: str) -> None:
        assert finish.validate_done_payload(_valid_done_payload(completed_at_utc=timestamp)) == []

    @pytest.mark.parametrize(
        "timestamp",
        [
            "2026-12-31T14:46:29+05:30",
            "2026-12-31T14:46:29-07:00",
            "2026-12-31T14:46:29",
            "2026-12-31",
            "",
        ],
    )
    def test_iso_utc_rejects_non_utc_or_naive(self, timestamp: str) -> None:
        errors = finish.validate_done_payload(_valid_done_payload(completed_at_utc=timestamp))
        assert any("completed_at_utc" in err for err in errors)

    @pytest.mark.parametrize(
        "url",
        [
            "https://",
            "http://",
            "https://example.com/path with spaces",
            "ftp://example.com/pr/1",
            "",
        ],
    )
    def test_pr_url_rejects_malformed_urls(self, url: str) -> None:
        errors = finish.validate_done_payload(_valid_done_payload(pr_url=url))
        assert any("pr_url" in err for err in errors)

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf])
    def test_receipts_reject_non_finite_floats(self, bad_val: float) -> None:
        errors = finish.validate_done_payload(
            _valid_done_payload(receipts={"nested": [1.0, bad_val]})
        )
        assert any("receipts" in err for err in errors)

    def test_parse_receipts_rejects_non_finite_json_constants(self) -> None:
        with pytest.raises(ValueError, match="Non-finite JSON constant not allowed"):
            finish._parse_receipts("[1, NaN, Infinity]")

    def test_atomic_write_done_json_rejects_nan(self, tmp_path: Path) -> None:
        target = tmp_path / "DONE.json"
        with pytest.raises(ValueError, match="Out of range float values"):
            finish.atomic_write_done_json(target, _valid_done_payload(extra=math.nan))
        assert not target.exists()

    def test_atomic_write_done_json_writes_bom_less_utf8_lf(self, tmp_path: Path) -> None:
        target = tmp_path / "DONE.json"
        payload = _valid_done_payload()
        finish.atomic_write_done_json(target, payload)
        raw = target.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf")
        assert b"\r\n" not in raw
        assert json.loads(raw.decode("utf-8")) == payload


def _status_args(**overrides: Any) -> argparse.Namespace:
    defaults: dict[str, Any] = {
        "manifest": "",
        "all_active": False,
        "tree": False,
        "ascii": False,
        "json": False,
        "summary": False,
        "format": "json",
        "shifts_dir": "",
        "repo_root": "",
        "max_age_hours": 24.0,
        "include_retired": False,
        "only_active": False,
        "all": False,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


class TestBusStatusHardening:
    @pytest.mark.parametrize("bad_age", [math.nan, math.inf, -math.inf, -1.0, "not-a-number"])
    def test_cmd_status_rejects_invalid_max_age_hours(
        self,
        bad_age: Any,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        rc = status.cmd_status(_status_args(max_age_hours=bad_age))
        assert rc == 2
        captured = capsys.readouterr()
        assert "max-age-hours" in captured.err

    def test_cmd_status_rejects_missing_manifest(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        missing = tmp_path / "does_not_exist.json"
        rc = status.cmd_status(_status_args(manifest=str(missing)))
        assert rc == 2
        captured = capsys.readouterr()
        assert "manifest" in captured.err.lower()

    def test_cmd_status_rejects_corrupt_manifest(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        bad_manifest = tmp_path / "corrupt.json"
        bad_manifest.write_text("{not valid json", encoding="utf-8")
        rc = status.cmd_status(_status_args(manifest=str(bad_manifest)))
        assert rc == 2
        captured = capsys.readouterr()
        assert "manifest" in captured.err.lower()

    def test_summarize_status_rows_sanitizes_elapsed_ms(self) -> None:
        class _DummyOb:
            def get_budget_ledger_summary(self) -> dict[str, Any]:
                return {}

            def get_cs_circuit_summary(self) -> dict[str, Any]:
                return {}

        for bad_elapsed in (math.nan, math.inf, -math.inf, -5.0):
            summary = status._summarize_status_rows([], elapsed_ms=bad_elapsed, ob=_DummyOb())
            assert summary["elapsed_ms"] == 0.0
