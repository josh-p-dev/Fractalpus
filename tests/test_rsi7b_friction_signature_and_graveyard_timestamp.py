"""Tests for RSI-7B (#9702): PS boilerplate stripping, graveyard timestamp_utc, and promotion yield."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.graveyard_cells.promotion import promote_candidates
from fractalpus.graveyard_cells.scar_store import record_graveyard_scar
from fractalpus.immune.friction_harvester import (
    extract_command_signature,
    harvest_verified_friction,
    normalize_friction_candidate_signature,
    strip_powershell_boilerplate,
)

_ISO_UTC_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _assert_valid_iso_utc_z(value: object) -> None:
    assert isinstance(value, str), f"expected str timestamp_utc, got {type(value).__name__}"
    assert _ISO_UTC_Z_RE.match(value), f"timestamp_utc not ISO-8601 UTC Z format: {value!r}"
    parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert parsed.year >= 2020


@pytest.mark.parametrize(
    ("cmd", "expected_tool"),
    [
        (
            (
                "Set-Location -LiteralPath 'proj_root' -ErrorAction Stop\n"
                "$env:FOO = 'bar'\n"
                "Write-Host '=== STEP 1 ==='\n"
                "pytest -q tests/test_alpha.py"
            ),
            "run_command:pytest",
        ),
        (
            "cd 'repo_dir'; $env:PYTHONPATH = 'repo_dir'; Write-Host \"=== RUFF ===\"; ruff check src/",
            "run_command:ruff",
        ),
        (
            (
                "Set-Location -LiteralPath 'wt_dir' -ErrorAction Stop "
                "$env:PYTHONPATH = (Get-Location).Path "
                "Write-Host \"=== CHECK ===\" "
                "python scripts/check_organ_wiring.py --base origin/main"
            ),
            "run_command:python",
        ),
        (
            "env_pythonpath = <PATH> ; gh pr checks 9702",
            "run_command:gh",
        ),
        (
            "Set-Location <PATH> ; Write-Host \"a; b\" ; pytest -q tests/test_quoted.py",
            "run_command:pytest",
        ),
    ],
)
def test_powershell_boilerplate_stripped_to_real_command_signature(
    cmd: str,
    expected_tool: str,
) -> None:
    stripped = strip_powershell_boilerplate(cmd)
    assert stripped
    sig = extract_command_signature(cmd, tool_name="run_command")
    assert sig == expected_tool
    assert not sig.endswith(":set-location")
    assert not sig.endswith(":write-host")
    assert not sig.endswith(":cd")


def test_pure_set_location_falls_back_safely_without_crashing() -> None:
    for pure in (
        "Set-Location -LiteralPath 'repo_dir' -ErrorAction Stop",
        "cd repo_dir",
        "Set-Location repo_dir; $env:FOO = 'bar'; Write-Host 'done'",
        "",
        "   \n  ",
    ):
        stripped = strip_powershell_boilerplate(pure)
        assert stripped == ""
        sig = extract_command_signature(pure, tool_name="run_command")
        assert sig.startswith("run_command:")

    rec = {
        "tool_name": "run_command",
        "signature": "run_command:set-location",
        "command_skeleton": "Set-Location -LiteralPath <PATH> -ErrorAction Stop",
    }
    assert normalize_friction_candidate_signature(rec) == "run_command:set-location"


def test_harvest_verified_friction_normalizes_ps_boilerplate_candidates(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    rt_dir = ops_dir / "runtime"
    rt_dir.mkdir(parents=True)
    cand_path = rt_dir / "friction_candidates.jsonl"
    row = {
        "candidate_id": "cand-ps-1",
        "tool_name": "run_command",
        "signature": "run_command:set-location",
        "command_skeleton": (
            "Set-Location -LiteralPath <PATH> -ErrorAction Stop\n"
            "$env:PYTHONPATH = <PATH>\n"
            "Write-Host '=== PYTEST ==='\n"
            "pytest -q tests/test_sample.py"
        ),
        "status": "error",
        "exit_code": 1,
        "falsifying_receipt": "sha256:" + ("a" * 64),
    }
    cand_path.write_text(json.dumps(row) + "\n", encoding="utf-8")

    result = harvest_verified_friction(tmp_path, ops_dir=ops_dir)
    assert len(result.active_frictions) == 1
    item = result.active_frictions[0]
    assert item.raw_context["signature"] == "run_command:pytest"
    assert item.raw_context["raw_signature"] == "run_command:set-location"
    assert item.title == "run_command:pytest"


def test_scar_store_always_emits_normalized_timestamp_utc(tmp_path: Path) -> None:
    gy_path = tmp_path / ".ops" / "graveyard.jsonl"

    rec_default = record_graveyard_scar(
        tmp_path,
        summary="pytest failed on missing fixture",
        trust_tier="receipt_verified",
        falsifying_receipt="sha256:" + ("b" * 64),
        graveyard_path=gy_path,
    )
    _assert_valid_iso_utc_z(rec_default["timestamp_utc"])

    rec_offset = record_graveyard_scar(
        tmp_path,
        summary="ruff failed on unused import",
        trust_tier="receipt_verified",
        falsifying_receipt="sha256:" + ("c" * 64),
        timestamp_utc="2027-01-02T03:30:00+00:00",
        graveyard_path=gy_path,
    )
    assert rec_offset["timestamp_utc"] == "2027-01-02T03:30:00Z"

    lines = [json.loads(line) for line in gy_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 2
    for row in lines:
        _assert_valid_iso_utc_z(row["timestamp_utc"])


def test_promote_candidates_reports_honest_yield_and_stamps_hit_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    rt_dir = ops_dir / "runtime"
    rt_dir.mkdir(parents=True)
    gy_path = ops_dir / "graveyard.jsonl"
    idx_path = ops_dir / "graveyard_scars_index.json"
    cand_path = rt_dir / "friction_candidates.jsonl"

    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    empty_res = promote_candidates(
        tmp_path,
        graveyard_path=gy_path,
        index_path=idx_path,
        candidates_path=cand_path,
    )
    assert empty_res["promoted_count"] == 0
    assert empty_res["deduped_count"] == 0
    assert empty_res["yield_count"] == 0
    assert empty_res["effective"] is False
    assert empty_res["yield_rate"] == 0.0

    cand = {
        "source": "tool_failure",
        "tool_name": "run_command",
        "signature": "run_command:pytest",
        "summary": "pytest exit 1 on integration suite",
        "severity": "P1",
        "recurrence": 2,
        "falsifying_receipt": "sha256:" + ("d" * 64),
    }
    cand_path.write_text(json.dumps(cand) + "\n", encoding="utf-8")

    first = promote_candidates(
        tmp_path,
        graveyard_path=gy_path,
        index_path=idx_path,
        candidates_path=cand_path,
    )
    assert first["promoted_count"] == 1
    assert first["deduped_count"] == 0
    assert first["yield_count"] == 1
    assert first["total_candidates"] == 1
    assert first["effective"] is True
    assert first["yield_rate"] == 1.0

    second = promote_candidates(
        tmp_path,
        graveyard_path=gy_path,
        index_path=idx_path,
        candidates_path=cand_path,
    )
    assert second["promoted_count"] == 0
    assert second["deduped_count"] == 1
    assert second["hit_count"] == 1
    assert second["yield_count"] == 1
    assert second["total_candidates"] == 1
    assert second["effective"] is True
    assert second["yield_rate"] == 1.0

    rows = [json.loads(line) for line in gy_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 2
    for row in rows:
        _assert_valid_iso_utc_z(row["timestamp_utc"])
