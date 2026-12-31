"""Behavioral unit tests for match_command_blood_s0 tie-breaking and --base CLI alias."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from fractalpus.smartscripts.adhoc_interceptor import match_command_blood_s0
from scripts import check_organ_wiring


def test_match_command_blood_s0_python_fallback_tiebreaks_lexicographically(tmp_path: Path) -> None:
    """Equal motif scores in python fallback must deterministically pick lowest capability_id."""
    missing_bin = tmp_path / "missing_bin"
    entry_z = {
        "capability_id": "cap_z",
        "motifs": ["status check"],
        "replacement_command": "fractalpus smartscripts run cap_z",
    }
    entry_a = {
        "capability_id": "cap_a",
        "motifs": ["status check"],
        "replacement_command": "fractalpus smartscripts run cap_a",
    }

    res_za = match_command_blood_s0("echo status check", [entry_z, entry_a], binary_path=missing_bin)
    res_az = match_command_blood_s0("echo status check", [entry_a, entry_z], binary_path=missing_bin)

    assert res_za["ok"] is True
    assert res_za["matched"] is True
    assert res_za["engine"] == "python_fallback"
    assert res_za["capability_id"] == "cap_a"

    assert res_az["ok"] is True
    assert res_az["matched"] is True
    assert res_az["engine"] == "python_fallback"
    assert res_az["capability_id"] == "cap_a"


def test_check_organ_wiring_base_alias_matches_diff_base() -> None:
    """--base must forward the exact ref to audit_organ_wiring(diff_base=...)."""
    dummy_report = {
        "ok": True,
        "mode": "diff",
        "counts": {
            "organs_checked": 0,
            "wired_and_consumed": 0,
            "integration_gaps": 0,
            "unrealized_potential": 0,
            "findings": 0,
        },
        "findings": [],
        "parse_errors": [],
        "latency_ms": 0.1,
    }

    with patch.object(check_organ_wiring, "audit_organ_wiring", return_value=dummy_report) as mock_audit:
        rc_base = check_organ_wiring.main(["--base", "origin/main", "--no-ledger", "--json"])
        rc_diff_base = check_organ_wiring.main(["--diff-base", "origin/main", "--no-ledger", "--json"])

    assert rc_base == 0
    assert rc_diff_base == 0
    assert mock_audit.call_count == 2
    assert mock_audit.call_args_list[0].kwargs["diff_base"] == "origin/main"
    assert mock_audit.call_args_list[1].kwargs["diff_base"] == "origin/main"
