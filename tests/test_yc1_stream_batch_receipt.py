"""Tests for YC-1 (#7550) stream batch receipt validation and persistence."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.release_train import receipts
from fractalpus.release_train.stream_batch_receipt import (
    SCHEMA_VERSION,
    load_latest_stream_batch_receipt,
    validate_stream_batch_receipt,
    write_stream_batch_receipt,
)

BASE_SHA = "1111111aaaaaaa"
HEAD_SHA_1 = "2222222bbbbbbb"
HEAD_SHA_2 = "3333333ccccccc"


def _make_entry(
    pr_number: int = 101,
    *,
    base_sha: str = BASE_SHA,
    head_sha: str = HEAD_SHA_1,
    parent_sha: str | None = None,
    status: str = "green",
    checks: dict[str, Any] | None = None,
    include_checks: bool = True,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "pr_number": pr_number,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "status": status,
    }
    if parent_sha is not None:
        entry["parent_sha"] = parent_sha
    if include_checks:
        entry["checks"] = checks if checks is not None else {
            "status": "passed",
            "head_sha": head_sha,
        }
    return entry


def _make_payload(
    entries: list[dict[str, Any]] | None = None,
    *,
    base_sha: str | None = BASE_SHA,
    schema_version: Any = SCHEMA_VERSION,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": schema_version,
        "entries": entries if entries is not None else [_make_entry()],
    }
    if base_sha is not None:
        payload["base_sha"] = base_sha
    return payload


class TestValidReceipts:
    def test_valid_disjoint_batch_receipt(self) -> None:
        payload = _make_payload(
            entries=[
                _make_entry(101, base_sha=BASE_SHA, head_sha=HEAD_SHA_1),
                _make_entry(102, base_sha=BASE_SHA, head_sha=HEAD_SHA_2),
            ],
            base_sha=BASE_SHA,
        )
        verdict = validate_stream_batch_receipt(payload, require_chain_continuity=False)

        assert verdict["ok"] is True
        assert verdict["violations"] == []
        assert verdict["entries_checked"] == 2
        assert verdict["schema_version"] == SCHEMA_VERSION
        assert len(verdict["batch_sha256"]) == 64

        # Digest must be deterministic across repeated calls.
        verdict_repeat = validate_stream_batch_receipt(payload, require_chain_continuity=False)
        assert verdict_repeat["batch_sha256"] == verdict["batch_sha256"]

    def test_valid_chain_continuity_with_base_sha(self) -> None:
        payload = _make_payload(
            entries=[
                _make_entry(201, base_sha=BASE_SHA, head_sha=HEAD_SHA_1),
                _make_entry(202, base_sha=HEAD_SHA_1, head_sha=HEAD_SHA_2),
            ],
            base_sha=None,
        )
        verdict = validate_stream_batch_receipt(payload, require_chain_continuity=True)

        assert verdict["ok"] is True
        assert verdict["violations"] == []
        assert verdict["entries_checked"] == 2
        assert verdict["schema_version"] == SCHEMA_VERSION

    def test_valid_chain_continuity_with_parent_sha(self) -> None:
        payload = _make_payload(
            entries=[
                _make_entry(301, base_sha=BASE_SHA, head_sha=HEAD_SHA_1),
                _make_entry(
                    302,
                    base_sha=BASE_SHA,
                    parent_sha=HEAD_SHA_1.upper(),
                    head_sha=HEAD_SHA_2,
                ),
            ],
            base_sha=None,
        )
        verdict = validate_stream_batch_receipt(payload, require_chain_continuity=True)

        assert verdict["ok"] is True
        assert verdict["violations"] == []
        assert verdict["entries_checked"] == 2


class TestBucketAHygiene:
    def test_rejects_secret_token(self) -> None:
        # Constructed via concatenation so repository hygiene scanners never flag this test.
        fake_secret = "gh" + "p_" + ("A1b2C3d4" * 5)
        payload = _make_payload(entries=[_make_entry(101, head_sha=HEAD_SHA_1)])
        payload["note"] = fake_secret

        verdict = validate_stream_batch_receipt(payload)
        assert verdict["ok"] is False
        assert verdict["violations"]

    def test_rejects_windows_host_path(self) -> None:
        fake_win_path = "C:" + "\\Us" + "ers\\" + "alice" + "\\repo\\file.py"
        payload = _make_payload(entries=[_make_entry(101, head_sha=HEAD_SHA_1)])
        payload["note"] = fake_win_path

        verdict = validate_stream_batch_receipt(payload)
        assert verdict["ok"] is False
        assert verdict["violations"]

    def test_rejects_posix_home_path(self) -> None:
        fake_posix_path = "/Us" + "ers/" + "alice" + "/repo/file.py"
        payload = _make_payload(entries=[_make_entry(101, head_sha=HEAD_SHA_1)])
        payload["note"] = fake_posix_path

        verdict = validate_stream_batch_receipt(payload)
        assert verdict["ok"] is False
        assert verdict["violations"]


class TestShaContinuity:
    def test_rejects_empty_batch(self) -> None:
        verdict = validate_stream_batch_receipt(_make_payload(entries=[]))
        assert verdict["ok"] is False
        assert any("empty" in v.lower() for v in verdict["violations"])

    @pytest.mark.parametrize(
        "bad_sha",
        [
            "zzzzzzz",          # non-hex
            "abc123",           # too short (6)
            "a" * 65,           # too long (65)
            "",                 # empty
        ],
    )
    def test_rejects_malformed_sha(self, bad_sha: str) -> None:
        payload = _make_payload(
            entries=[_make_entry(101, base_sha=BASE_SHA, head_sha=bad_sha)],
            base_sha=BASE_SHA,
        )
        verdict = validate_stream_batch_receipt(payload)
        assert verdict["ok"] is False
        assert any("head_sha" in v for v in verdict["violations"])

    def test_rejects_duplicate_pr_numbers(self) -> None:
        payload = _make_payload(
            entries=[
                _make_entry(404, base_sha=BASE_SHA, head_sha=HEAD_SHA_1),
                _make_entry(404, base_sha=BASE_SHA, head_sha=HEAD_SHA_2),
            ],
            base_sha=BASE_SHA,
        )
        verdict = validate_stream_batch_receipt(payload)
        assert verdict["ok"] is False
        assert any("duplicate PR number 404" in v for v in verdict["violations"])

    def test_rejects_broken_chain_continuity(self) -> None:
        payload = _make_payload(
            entries=[
                _make_entry(501, base_sha=BASE_SHA, head_sha=HEAD_SHA_1),
                _make_entry(502, base_sha=BASE_SHA, head_sha=HEAD_SHA_2),
            ],
            base_sha=None,
        )
        verdict = validate_stream_batch_receipt(payload, require_chain_continuity=True)
        assert verdict["ok"] is False
        assert any("SHA chain broken" in v for v in verdict["violations"])

    def test_rejects_inconsistent_base_sha_in_disjoint_mode(self) -> None:
        other_base = "9999999ddddddd"
        payload = _make_payload(
            entries=[
                _make_entry(601, base_sha=BASE_SHA, head_sha=HEAD_SHA_1),
                _make_entry(602, base_sha=other_base, head_sha=HEAD_SHA_2),
            ],
            base_sha=BASE_SHA,
        )
        verdict = validate_stream_batch_receipt(payload, require_chain_continuity=False)
        assert verdict["ok"] is False
        assert any("does not match batch base_sha" in v for v in verdict["violations"])


class TestZeroFakeGreen:
    @pytest.mark.parametrize("status", ["green", "merged", "verified"])
    def test_rejects_green_status_when_checks_missing(self, status: str) -> None:
        payload = _make_payload(
            entries=[_make_entry(701, status=status, include_checks=False)],
        )
        verdict = validate_stream_batch_receipt(payload)
        assert verdict["ok"] is False
        assert any("requires checks/ci receipt" in v for v in verdict["violations"])

    def test_rejects_green_status_when_checks_failed(self) -> None:
        payload = _make_payload(
            entries=[
                _make_entry(
                    702,
                    status="merged",
                    checks={"status": "failed", "head_sha": HEAD_SHA_1},
                )
            ],
        )
        verdict = validate_stream_batch_receipt(payload)
        assert verdict["ok"] is False
        assert any("conflicts with checks.status" in v for v in verdict["violations"])

    def test_rejects_skipped_checks_without_reason(self) -> None:
        payload = _make_payload(
            entries=[
                _make_entry(
                    703,
                    status="pending",
                    checks={"status": "skipped", "head_sha": HEAD_SHA_1},
                )
            ],
        )
        verdict = validate_stream_batch_receipt(payload)
        assert verdict["ok"] is False
        assert any("requires a non-empty reason" in v for v in verdict["violations"])

    def test_rejects_checks_head_sha_mismatch(self) -> None:
        payload = _make_payload(
            entries=[
                _make_entry(
                    704,
                    status="verified",
                    head_sha=HEAD_SHA_1,
                    checks={"status": "passed", "head_sha": HEAD_SHA_2},
                )
            ],
        )
        verdict = validate_stream_batch_receipt(payload)
        assert verdict["ok"] is False
        assert any("does not match entry head_sha" in v for v in verdict["violations"])


class TestSchemaAndNonFinite:
    @pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf])
    def test_rejects_non_finite_json_values(self, bad_value: float) -> None:
        payload = _make_payload()
        payload["metric"] = bad_value
        verdict = validate_stream_batch_receipt(payload)
        assert verdict["ok"] is False
        assert verdict["violations"]

    def test_rejects_non_dict_payload(self) -> None:
        verdict = validate_stream_batch_receipt(["not", "a", "dict"])
        assert verdict["ok"] is False
        assert verdict["entries_checked"] == 0
        assert verdict["batch_sha256"] == ""

    def test_rejects_missing_required_fields(self) -> None:
        verdict = validate_stream_batch_receipt({})
        assert verdict["ok"] is False
        assert any("schema_version" in v for v in verdict["violations"])

    def test_rejects_bool_where_int_expected(self) -> None:
        payload_bad_ver = _make_payload(schema_version=True)
        verdict_ver = validate_stream_batch_receipt(payload_bad_ver)
        assert verdict_ver["ok"] is False
        assert any("schema_version" in v for v in verdict_ver["violations"])

        entry = _make_entry(pr_number=101)
        entry["pr_number"] = True
        verdict_pr = validate_stream_batch_receipt(_make_payload(entries=[entry]))
        assert verdict_pr["ok"] is False
        assert any("pr_number" in v for v in verdict_pr["violations"])


class TestPersistenceWiring:
    def test_write_and_load_via_receipts_module(self, tmp_path: Path) -> None:
        payload = _make_payload(entries=[_make_entry(801, head_sha=HEAD_SHA_1)])
        written_path = receipts.write_stream_batch_receipt(tmp_path, payload)

        assert written_path.is_file()
        latest_path = tmp_path / ".ops" / "release_train" / "stream_batch_latest.json"
        assert latest_path.is_file()

        loaded = receipts.load_latest_stream_batch_receipt(tmp_path)
        assert loaded == payload
        assert load_latest_stream_batch_receipt(tmp_path) == payload

    def test_write_rejects_invalid_payload_fail_closed(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="Invalid stream batch receipt"):
            write_stream_batch_receipt(tmp_path, _make_payload(entries=[]))

        latest_path = tmp_path / ".ops" / "release_train" / "stream_batch_latest.json"
        assert not latest_path.exists()

    def test_load_returns_none_when_missing(self, tmp_path: Path) -> None:
        assert receipts.load_latest_stream_batch_receipt(tmp_path) is None

    def test_load_returns_none_when_corrupt_json(self, tmp_path: Path) -> None:
        out_dir = tmp_path / ".ops" / "release_train"
        out_dir.mkdir(parents=True)
        (out_dir / "stream_batch_latest.json").write_text("{bad json", encoding="utf-8")

        assert receipts.load_latest_stream_batch_receipt(tmp_path) is None

    def test_load_returns_none_when_non_finite_json(self, tmp_path: Path) -> None:
        out_dir = tmp_path / ".ops" / "release_train"
        out_dir.mkdir(parents=True)
        raw = json.dumps({"schema_version": 1, "entries": [], "bad": float("nan")}, allow_nan=True)
        (out_dir / "stream_batch_latest.json").write_text(raw, encoding="utf-8")

        assert receipts.load_latest_stream_batch_receipt(tmp_path) is None
