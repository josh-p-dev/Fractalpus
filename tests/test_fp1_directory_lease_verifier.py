"""Adversarial falsification tests for bus directory lease fencing verifier."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from fractalpus.bus_cells import directory_lease_verifier as dlv
from fractalpus.bus_cells import role_routing_cell


def _make_entry(
    role_key: str = "l1/chief_of_staff",
    *,
    rotation_seq: int = 1,
    lease_cid: str = "cid-alpha-001",
    fenced_at_utc: str = "2027-01-01T12:00:00Z",
    status: str = "active",
    **extra: Any,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "role_key": role_key,
        "rotation_seq": rotation_seq,
        "lease_cid": lease_cid,
        "fenced_at_utc": fenced_at_utc,
        "status": status,
    }
    record.update(extra)
    return record


def _assert_utc_iso(ts: str) -> None:
    parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timedelta(0)


def _assert_fail_closed(result: dlv.LeaseVerificationResult, expected_reason: str | None = None) -> None:
    assert result.ok is False
    assert result.error_code == "LEASE_FENCE_CONFLICT"
    assert len(result.violations) >= 1
    _assert_utc_iso(result.verified_at_utc)
    if expected_reason is not None:
        reasons = {v.get("reason") for v in result.violations}
        assert expected_reason in reasons, f"Expected {expected_reason!r} in {reasons!r}"
    for violation in result.violations:
        assert violation.get("code") == "LEASE_FENCE_CONFLICT"


class TestCleanDirectoryShapes:
    """1. Clean directory entries pass across all supported payload shapes."""

    def _assert_clean(self, result: dlv.LeaseVerificationResult, expected_count: int) -> None:
        assert result.ok is True
        assert result.error_code == ""
        assert result.violations == []
        assert len(result.verified_entries) == expected_count
        _assert_utc_iso(result.verified_at_utc)

        as_dict = result.to_dict()
        assert as_dict["ok"] is True
        assert as_dict["error_code"] == ""
        assert as_dict["violations"] == []
        assert len(as_dict["verified_entries"]) == expected_count
        assert as_dict["verified_at_utc"] == result.verified_at_utc
        # Ensure defensive copy in to_dict()
        as_dict["verified_entries"][0]["role_key"] = "mutated"
        assert result.verified_entries[0]["role_key"] != "mutated"

    def test_list_of_entry_dicts(self) -> None:
        payload = [
            _make_entry("l1/build", rotation_seq=0, lease_cid="cid-1"),
            _make_entry("l2/tests", rotation_seq=3, lease_cid="cid-2", fenced_at_utc="2027-01-01T12:05:00+00:00"),
        ]
        result = dlv.verify_bus_directory_entries(payload)
        self._assert_clean(result, 2)

    def test_entries_list_wrapper(self) -> None:
        payload = {
            "entries": [
                _make_entry("l1/ops", rotation_seq=1, lease_cid="cid-ops"),
            ]
        }
        result = dlv.verify_bus_directory_entries(payload)
        self._assert_clean(result, 1)

    def test_entries_mapping_wrapper(self) -> None:
        payload = {
            "entries": {
                "l1/ops": {
                    "rotation_seq": 2,
                    "lease_cid": "cid-ops",
                    "fenced_at_utc": "2027-01-01T12:00:00Z",
                    "status": "active",
                },
                "l2/qa": {
                    "rotation_seq": 5,
                    "lease_cid": "cid-qa",
                    "fenced_at_utc": "2027-01-01T12:01:00+00:00",
                    "status": "active",
                },
            }
        }
        result = dlv.verify_bus_directory_entries(payload)
        self._assert_clean(result, 2)
        role_keys = {entry["role_key"] for entry in result.verified_entries}
        assert role_keys == {"l1/ops", "l2/qa"}

    def test_conversations_wrapper(self) -> None:
        payload = {
            "conversations": [
                _make_entry("l0/lead", rotation_seq=10, lease_cid="cid-l0"),
            ]
        }
        result = dlv.verify_bus_directory_entries(payload)
        self._assert_clean(result, 1)

    def test_role_keyed_mapping(self) -> None:
        payload = {
            "l1/release": {
                "rotation_seq": 4,
                "lease_cid": "cid-rel",
                "fenced_at_utc": "2027-01-01T12:00:00Z",
            }
        }
        result = dlv.verify_bus_directory_entries(payload)
        self._assert_clean(result, 1)
        assert result.verified_entries[0]["role_key"] == "l1/release"


class TestRotationSequenceInvariants:
    """2-4. Monotonic non-negative int rotation_seq rules (excluding bool)."""

    def test_regression_vs_baseline_fails_closed(self) -> None:
        entries = [_make_entry("l1/ops", rotation_seq=4, lease_cid="cid-new")]
        result = dlv.verify_bus_directory_entries(
            entries,
            baseline_rotation_seq={"l1/ops": 5},
        )
        _assert_fail_closed(result, "rotation_seq_regression_vs_baseline")
        assert result.violations[0]["rotation_seq"] == 4
        assert result.violations[0]["baseline_rotation_seq"] == 5

    def test_equal_to_baseline_passes(self) -> None:
        entries = [_make_entry("l1/ops", rotation_seq=5, lease_cid="cid-eq")]
        result = dlv.verify_bus_directory_entries(
            entries,
            baseline_rotation_seq={"l1/ops": 5},
        )
        assert result.ok is True
        assert result.error_code == ""

    def test_regression_across_sequence_for_same_role_fails_closed(self) -> None:
        entries = [
            _make_entry("l1/ops", rotation_seq=3, lease_cid="cid-old", status="retired"),
            _make_entry("l1/ops", rotation_seq=2, lease_cid="cid-new", status="active"),
        ]
        result = dlv.verify_bus_directory_entries(entries)
        _assert_fail_closed(result, "rotation_seq_regression")
        assert result.violations[0]["previous_rotation_seq"] == 3
        assert result.violations[0]["rotation_seq"] == 2

    @pytest.mark.parametrize("bad_seq", [-1, -99, True, False, "2", 1.5, None])
    def test_invalid_rotation_seq_values_fail_closed(self, bad_seq: Any) -> None:
        entries = [_make_entry("l1/ops", rotation_seq=bad_seq)]
        result = dlv.verify_bus_directory_entries(entries)
        _assert_fail_closed(result, "rotation_seq_invalid")


class TestExclusiveActiveLeaseInvariants:
    """5-7. Split-brain, duplicate active holders, and valid rotation."""

    def test_duplicate_active_different_lease_cid_split_brain_fails_closed(self) -> None:
        entries = [
            _make_entry("l1/ops", rotation_seq=1, lease_cid="cid-a", status="active"),
            _make_entry("l1/ops", rotation_seq=2, lease_cid="cid-b", status="active"),
        ]
        result = dlv.verify_bus_directory_entries(entries)
        _assert_fail_closed(result, "split_brain_active_holders")

    def test_duplicate_active_same_lease_cid_fails_closed(self) -> None:
        entries = [
            _make_entry("l1/ops", rotation_seq=1, lease_cid="cid-same", status="active"),
            _make_entry("l1/ops", rotation_seq=2, lease_cid="cid-same", status="active"),
        ]
        result = dlv.verify_bus_directory_entries(entries)
        _assert_fail_closed(result, "duplicate_active_holder")

    @pytest.mark.parametrize("inactive_status", ["retired", "closed", "completed", "done", "expired"])
    def test_valid_rotation_inactive_then_active_passes(self, inactive_status: str) -> None:
        entries = [
            _make_entry("l1/ops", rotation_seq=1, lease_cid="cid-old", status=inactive_status),
            _make_entry("l1/ops", rotation_seq=2, lease_cid="cid-new", status="active"),
        ]
        result = dlv.verify_bus_directory_entries(entries)
        assert result.ok is True
        assert result.error_code == ""
        assert result.violations == []
        assert [
            (e["role_key"], e["lease_cid"], e["rotation_seq"], e["status"])
            for e in result.verified_entries
        ] == [
            ("l1/ops", "cid-old", 1, inactive_status),
            ("l1/ops", "cid-new", 2, "active"),
        ]


class TestFieldValidationInvariants:
    """8-10. lease_cid, fenced_at_utc, and role_key strict validation."""

    @pytest.mark.parametrize("bad_cid", ["", "   ", "\t\n", None, 123, ["cid"]])
    def test_invalid_or_missing_lease_cid_on_active_fails_closed(self, bad_cid: Any) -> None:
        entry = _make_entry("l1/ops", rotation_seq=1)
        if bad_cid is None:
            entry.pop("lease_cid", None)
        else:
            entry["lease_cid"] = bad_cid
        result = dlv.verify_bus_directory_entries([entry])
        _assert_fail_closed(result)

    def test_missing_lease_cid_explicit_none_fails_closed(self) -> None:
        entry = _make_entry("l1/ops", rotation_seq=1, lease_cid=None)  # type: ignore[arg-type]
        result = dlv.verify_bus_directory_entries([entry])
        _assert_fail_closed(result, "lease_cid_invalid_type")

    @pytest.mark.parametrize(
        "bad_ts",
        [
            None,
            "",
            "   ",
            "not-a-timestamp",
            "2027-01-01T12:00:00",
            "2027-01-01T12:00:00+02:00",
            "2027-01-01T12:00:00-05:00",
            1700000000,
        ],
    )
    def test_invalid_fenced_at_utc_fails_closed(self, bad_ts: Any) -> None:
        entry = _make_entry("l1/ops", rotation_seq=1)
        if bad_ts is None:
            entry.pop("fenced_at_utc", None)
        else:
            entry["fenced_at_utc"] = bad_ts
        result = dlv.verify_bus_directory_entries([entry])
        _assert_fail_closed(result)

    @pytest.mark.parametrize(
        "good_ts",
        [
            "2027-01-01T12:00:00Z",
            "2027-01-01T12:00:00+00:00",
            "2027-01-01T12:00:00.123456Z",
            datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc).isoformat(),
        ],
    )
    def test_valid_utc_fenced_at_utc_passes(self, good_ts: str) -> None:
        result = dlv.verify_bus_directory_entries([_make_entry(fenced_at_utc=good_ts)])
        assert result.ok is True
        assert result.error_code == ""

    @pytest.mark.parametrize("bad_role", [None, "", "   ", 42, ["l1/ops"]])
    def test_invalid_or_missing_role_key_fails_closed(self, bad_role: Any) -> None:
        entry = _make_entry(rotation_seq=1)
        if bad_role is None:
            entry.pop("role_key", None)
        else:
            entry["role_key"] = bad_role
        result = dlv.verify_bus_directory_entries([entry])
        _assert_fail_closed(result)


class TestMalformedPayloadsAndFileLoader:
    """11-12. Malformed top-level payloads and verify_bus_directory_file behavior."""

    @pytest.mark.parametrize("payload", [None, "string", 123, [123]])
    def test_malformed_top_level_payloads_fail_closed(self, payload: Any) -> None:
        result = dlv.verify_bus_directory_entries(payload)  # type: ignore[arg-type]
        _assert_fail_closed(result)

    def test_file_loader_valid_json_with_utf8_bom_passes(self, tmp_path: Any) -> None:
        target = tmp_path / "directory.json"
        content = json.dumps({"entries": [_make_entry("l1/bom", rotation_seq=7, lease_cid="cid-bom")]})
        target.write_bytes(b"\xef\xbb\xbf" + content.encode("utf-8"))

        result = dlv.verify_bus_directory_file(target)
        assert result.ok is True
        assert result.error_code == ""
        assert result.verified_entries[0]["role_key"] == "l1/bom"

    def test_file_loader_malformed_json_fails_closed(self, tmp_path: Any) -> None:
        target = tmp_path / "broken.json"
        target.write_text("{not valid json", encoding="utf-8")

        result = dlv.verify_bus_directory_file(target)
        _assert_fail_closed(result)
        assert any(str(v.get("reason", "")).startswith("json_decode_error:") for v in result.violations)

    def test_file_loader_missing_file_fails_closed(self, tmp_path: Any) -> None:
        missing = tmp_path / "does_not_exist.json"
        result = dlv.verify_bus_directory_file(missing)
        _assert_fail_closed(result)
        assert any(str(v.get("reason", "")).startswith("file_read_error:") for v in result.violations)

    def test_file_loader_invalid_json_top_level_fails_closed(self, tmp_path: Any) -> None:
        target = tmp_path / "scalar.json"
        target.write_text("123", encoding="utf-8")

        result = dlv.verify_bus_directory_file(target)
        _assert_fail_closed(result, "malformed_payload_type")


class TestRoleRoutingCellWiring:
    """13. Wiring integration test on role_routing_cell."""

    def test_constant_exported(self) -> None:
        assert role_routing_cell.LEASE_FENCE_CONFLICT == "LEASE_FENCE_CONFLICT"

    def test_verify_role_directory_leases_in_memory(self) -> None:
        clean = [_make_entry("l1/wire", rotation_seq=1, lease_cid="cid-w1")]
        ok_res = role_routing_cell.verify_role_directory_leases(clean)
        assert ok_res.ok is True
        assert ok_res.error_code == ""

        conflict = [
            _make_entry("l1/wire", rotation_seq=1, lease_cid="cid-w1", status="active"),
            _make_entry("l1/wire", rotation_seq=2, lease_cid="cid-w2", status="active"),
        ]
        bad_res = role_routing_cell.verify_role_directory_leases(conflict)
        _assert_fail_closed(bad_res, "split_brain_active_holders")

    def test_verify_role_directory_leases_from_path(self, tmp_path: Any) -> None:
        clean_file = tmp_path / "clean_dir.json"
        clean_file.write_text(
            json.dumps([_make_entry("l1/path", rotation_seq=3, lease_cid="cid-p1")]),
            encoding="utf-8",
        )
        ok_res = role_routing_cell.verify_role_directory_leases(
            clean_file,
            baseline_rotation_seq={"l1/path": 3},
        )
        assert ok_res.ok is True
        assert ok_res.error_code == ""

        regressed_res = role_routing_cell.verify_role_directory_leases(
            clean_file,
            baseline_rotation_seq={"l1/path": 4},
        )
        _assert_fail_closed(regressed_res, "rotation_seq_regression_vs_baseline")
