"""Unit tests for scripts/cul_merge_radar_verifier.py."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cul_merge_radar_verifier as verifier  # noqa: E402


def _write_json(path: Path, payload: object) -> str:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def test_exact_parity_pass_unit_verified(tmp_path: Path) -> None:
    truth = [
        {
            "number": 101,
            "title": "Add verifier",
            "state": "OPEN",
            "isDraft": False,
            "statusCheckRollup": [{"conclusion": "SUCCESS", "state": "COMPLETED"}],
            "headRefName": "feat/verifier",
            "url": "https://github.com/org/repo/pull/101",
        },
        {
            "number": 102,
            "title": "Draft PR",
            "state": "OPEN",
            "isDraft": True,
            "statusCheckRollup": [{"state": "PENDING"}],
            "headRefName": "feat/draft",
            "url": "https://github.com/org/repo/pull/102",
        },
    ]
    rendered = [
        {"number": 101, "state": "OPEN", "ci": "SUCCESS"},
        {"number": 102, "state": "DRAFT", "ci": "PENDING"},
    ]
    receipt, code = verifier.verify_merge_radar(
        mode="unit",
        truth_json=_write_json(tmp_path / "truth.json", truth),
        rendered_json=_write_json(tmp_path / "rendered.json", rendered),
        foreground_interference=0,
    )
    assert code == 0
    assert receipt["status"] == "passed"
    assert receipt["verification_level"] == "unit_verified"
    assert receipt["parity"]["parity_ok"] is True


def test_missing_and_extra_pr_mismatch(tmp_path: Path) -> None:
    truth = [{"number": 1, "state": "OPEN", "isDraft": False, "statusCheckRollup": []}]
    rendered = [{"number": 2, "state": "OPEN", "ci": "NONE"}]
    receipt, code = verifier.verify_merge_radar(
        mode="unit",
        truth_json=_write_json(tmp_path / "truth.json", truth),
        rendered_json=_write_json(tmp_path / "rendered.json", rendered),
    )
    assert code == 1
    assert receipt["status"] == "failed"
    assert receipt["verification_level"] == "unverified"
    assert receipt["parity"]["missing_prs"] == [1]
    assert receipt["parity"]["extra_prs"] == [2]


def test_state_mismatch_draft_vs_open(tmp_path: Path) -> None:
    truth = [{"number": 7, "state": "OPEN", "isDraft": True, "statusCheckRollup": []}]
    rendered = [{"number": 7, "state": "OPEN", "ci": "NONE"}]
    receipt, code = verifier.verify_merge_radar(
        mode="unit",
        truth_json=_write_json(tmp_path / "truth.json", truth),
        rendered_json=_write_json(tmp_path / "rendered.json", rendered),
    )
    assert code == 1
    assert receipt["parity"]["state_mismatches"] == [
        {"number": 7, "truth_state": "DRAFT", "rendered_state": "OPEN"}
    ]


def test_ci_mismatch_rollup_vs_rendered(tmp_path: Path) -> None:
    truth = [
        {
            "number": 9,
            "state": "OPEN",
            "isDraft": False,
            "statusCheckRollup": [
                {"conclusion": "SUCCESS", "state": "COMPLETED"},
                {"conclusion": "FAILURE", "state": "COMPLETED"},
            ],
        }
    ]
    rendered = [{"number": 9, "state": "OPEN", "ci": "SUCCESS"}]
    receipt, code = verifier.verify_merge_radar(
        mode="unit",
        truth_json=_write_json(tmp_path / "truth.json", truth),
        rendered_json=_write_json(tmp_path / "rendered.json", rendered),
    )
    assert code == 1
    assert receipt["parity"]["ci_mismatches"] == [
        {"number": 9, "truth_ci": "FAILURE", "rendered_ci": "SUCCESS"}
    ]


def test_foreground_interference_fail_closed(tmp_path: Path) -> None:
    truth = [{"number": 12, "state": "OPEN", "isDraft": False, "statusCheckRollup": []}]
    rendered = [{"number": 12, "state": "OPEN", "ci": "NONE"}]
    receipt, code = verifier.verify_merge_radar(
        mode="unit",
        truth_json=_write_json(tmp_path / "truth.json", truth),
        rendered_json=_write_json(tmp_path / "rendered.json", rendered),
        foreground_interference=1,
    )
    assert code == 1
    assert receipt["status"] == "failed"
    assert receipt["verification_level"] == "unverified"
    assert any("foreground_interference" in r for r in receipt["reasons"])


def test_live_mode_missing_backend_or_gh_blocked(tmp_path: Path) -> None:
    # Missing rendered JSON & interference in live mode
    receipt, code = verifier.verify_merge_radar(mode="live")
    assert code == 2
    assert receipt["status"] == "blocked"
    assert receipt["verification_level"] == "unverified"

    # Missing gh CLI in live mode
    rendered_path = _write_json(tmp_path / "rendered.json", [])
    with patch.object(verifier.subprocess, "run", side_effect=FileNotFoundError("gh")):
        receipt, code = verifier.verify_merge_radar(
            mode="live",
            rendered_json=rendered_path,
            foreground_interference=0,
        )
    assert code == 2
    assert receipt["status"] == "blocked"
    assert receipt["verification_level"] == "unverified"


def test_honest_live_verified_vs_unit_verified(tmp_path: Path) -> None:
    truth = [
        {
            "number": 42,
            "title": "Live PR",
            "state": "OPEN",
            "isDraft": False,
            "statusCheckRollup": [{"conclusion": "SUCCESS", "state": "COMPLETED"}],
            "headRefName": "feat/live",
            "url": "https://github.com/org/repo/pull/42",
        }
    ]
    rendered_path = _write_json(
        tmp_path / "rendered.json",
        [{"number": 42, "state": "OPEN", "ci": "SUCCESS"}],
    )
    truth_path = _write_json(tmp_path / "truth.json", truth)

    unit_receipt, unit_code = verifier.verify_merge_radar(
        mode="unit",
        truth_json=truth_path,
        rendered_json=rendered_path,
        foreground_interference=0,
    )
    assert unit_code == 0
    assert unit_receipt["verification_level"] == "unit_verified"

    fake_proc = subprocess.CompletedProcess(
        args=["gh", "pr", "list"],
        returncode=0,
        stdout=json.dumps(truth),
        stderr="",
    )
    with patch.object(verifier.subprocess, "run", return_value=fake_proc):
        live_receipt, live_code = verifier.verify_merge_radar(
            mode="live",
            rendered_json=rendered_path,
            foreground_interference=0,
            repo="org/repo",
        )
    assert live_code == 0
    assert live_receipt["status"] == "passed"
    assert live_receipt["verification_level"] == "live_verified"


@pytest.mark.parametrize(
    "rollup,expected",
    [
        ([], "NONE"),
        ([{"conclusion": "SUCCESS"}], "SUCCESS"),
        ([{"state": "PENDING"}], "PENDING"),
        ([{"conclusion": "FAILURE"}], "FAILURE"),
    ],
)
def test_normalize_ci_from_rollup(rollup: list[dict[str, str]], expected: str) -> None:
    assert verifier.normalize_ci_from_rollup(rollup) == expected
