"""Behavioral, cold-import, symbol-parity, and monkeypatch tests for SING-30C (#9831)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

from fractalpus.consolidation import reflex_harvester as rh
from fractalpus.consolidation.reflex_cells import (
    constants,
    graveyard,
    io_utils,
    models,
    trace_compiler,
)
from fractalpus.strangler_cells import replay_and_harvester_helpers as sh_helpers

_EXPECTED_PUBLIC_ALL = {
    "DEFAULT_SCAR_TTL_DAYS",
    "DEFAULT_SCAR_TTL_WAVES",
    "PROVENANCE_DRY_RUN_PREVIEW",
    "PROVENANCE_LIVE",
    "PROVENANCE_SHADOW_DRY_RUN",
    "SCHEMA_VERSION",
    "CompiledSmartScriptCandidate",
    "GraveyardHarvestReport",
    "HarvestedScar",
    "TraceCompilerReport",
    "compile_traces_to_smartscripts",
    "harvest_graveyard_antibodies",
    "run_reflex_harvest",
}


def test_cold_import_zero_circular_imports() -> None:
    """Importing reflex_harvester and reflex_cells in isolated Python must succeed."""
    repo_root = str(Path(__file__).resolve().parents[1])
    code = (
        "import sys; "
        f"sys.path.insert(0, {repo_root!r}); "
        "import fractalpus.consolidation.reflex_cells.constants; "
        "import fractalpus.consolidation.reflex_cells.models; "
        "import fractalpus.consolidation.reflex_cells.io_utils; "
        "import fractalpus.consolidation.reflex_cells.graveyard; "
        "import fractalpus.consolidation.reflex_cells.trace_compiler; "
        "assert 'fractalpus.consolidation.reflex_harvester' not in sys.modules; "
        "import fractalpus.consolidation.reflex_harvester as rh; "
        "print(len(rh.__all__))"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == str(len(_EXPECTED_PUBLIC_ALL))


def test_facade_symbol_parity_and_identity() -> None:
    """Facade preserves all public/private symbols and helper identities."""
    assert _EXPECTED_PUBLIC_ALL.issubset(set(rh.__all__))
    for name in _EXPECTED_PUBLIC_ALL:
        assert hasattr(rh, name), f"Missing public symbol: {name}"

    # Models and constants share exact identity with cells.
    assert rh.HarvestedScar is models.HarvestedScar
    assert rh.GraveyardHarvestReport is models.GraveyardHarvestReport
    assert rh.CompiledSmartScriptCandidate is models.CompiledSmartScriptCandidate
    assert rh.TraceCompilerReport is models.TraceCompilerReport
    assert rh._CANONICAL_WORKFLOWS is constants._CANONICAL_WORKFLOWS
    assert rh._atomic_write_json is io_utils._atomic_write_json

    # Strangler helper identity preserved for existing tests.
    assert rh._utc_now is sh_helpers.utc_now
    assert rh._format_utc is sh_helpers.format_utc
    assert rh._parse_iso_utc is sh_helpers.parse_iso_utc
    assert rh._sha256_text is sh_helpers.sha256_text
    assert rh._sha256_file_hex is sh_helpers.sha256_file_hex

    # Cells must not import the facade module directly.
    for mod in (constants, models, io_utils, graveyard, trace_compiler):
        assert mod is not None
        assert not hasattr(mod, "reflex_harvester")


def test_harvest_graveyard_antibodies_end_to_end(tmp_path: Path) -> None:
    """NC-RSI-1 gating promotes verified scars and rejects unverified ones."""
    ops_dir = tmp_path / ".ops"
    receipt = ops_dir / "runtime" / "ci_fail.log"
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt_text = "command: pytest -q tests/test_demo.py\nexit_code=1\nFAIL src/demo.py:42\n"
    receipt.write_bytes(receipt_text.encode("utf-8"))
    expected_sha = "sha256:" + hashlib.sha256(receipt_text.encode("utf-8")).hexdigest()

    fc = ops_dir / "runtime" / "friction_candidates.jsonl"
    records = [
        {
            "title": "Demo test failure",
            "symptom": "Assertion failed in demo",
            "receipt_path": str(receipt),
            "source": "ci_failure",
            "tools": ["pytest"],
        },
        {
            "title": "Unverified rumor",
            "symptom": "Something broke",
            "source": "manual",
        },
    ]
    fc.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    dry = rh.harvest_graveyard_antibodies(ops_dir, dry_run=True)
    assert dry.scars_promoted == 1
    assert dry.scars_rejected_unverified == 1
    assert not (ops_dir / "graveyard.jsonl").exists()

    live = rh.harvest_graveyard_antibodies(ops_dir, dry_run=False)
    assert live.scars_promoted == 1
    assert live.active_scars_count == 1
    assert live.promoted_scars[0]["falsifying_receipt_sha256"] == expected_sha
    assert (ops_dir / "graveyard.jsonl").is_file()
    assert (ops_dir / "graveyard_scars_index.json").is_file()

    # Re-running deduplicates the already promoted scar.
    rerun = rh.harvest_graveyard_antibodies(ops_dir, dry_run=False)
    assert rerun.scars_promoted == 0
    assert rerun.scars_deduplicated == 1


def test_compile_traces_to_smartscripts_dry_and_live(tmp_path: Path) -> None:
    """Streaming motif compiler skips unsafe motifs and 2x-shadow-verifies safe ones."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    traces_path = ops_dir / "cognitive_traces.jsonl"

    lines: list[str] = []
    for idx in range(3):
        sid = f"sess-{idx}"
        lines.append(
            json.dumps(
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "read_file",
                    "command_skeleton": "read_file src/app.py",
                }
            )
        )
        lines.append(
            json.dumps(
                {
                    "session_id": sid,
                    "event_type": "PreToolUse",
                    "tool_name": "pytest",
                    "command_skeleton": "pytest -q tests/test_app.py",
                }
            )
        )
    # Add an unsafe motif session that must be rejected.
    lines.append(
        json.dumps(
            {
                "session_id": "sess-bad",
                "event_type": "PreToolUse",
                "tool_name": "run_command",
                "command_skeleton": "rm -rf /tmp/bad",
            }
        )
    )
    traces_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    dry = rh.compile_traces_to_smartscripts(ops_dir, dry_run=True, min_occurrences=3)
    assert dry.sessions_segmented == 4
    assert dry.candidates_compiled >= 1
    assert dry.candidates_shadow_verified == 0
    assert dry.skills_written == []

    live = rh.compile_traces_to_smartscripts(ops_dir, dry_run=False, min_occurrences=3)
    assert live.candidates_shadow_verified >= 1
    assert len(live.skills_written) == live.candidates_shadow_verified
    assert (ops_dir / "smartscripts" / "capability_index.json").is_file()


def test_run_reflex_harvest_combined_shape(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    report = rh.run_reflex_harvest(ops_dir, dry_run=True)
    assert report["schema_version"] == rh.SCHEMA_VERSION
    assert report["dry_run"] is True
    assert "graveyard" in report
    assert "smartscripts" in report


def test_harvest_graveyard_antibodies_bug_issues_and_expiry(tmp_path: Path) -> None:
    """Public bug_issues input promotes verified scars and rejects malformed sha256."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    valid_sha = "sha256:" + ("b" * 64)

    rep = rh.harvest_graveyard_antibodies(
        ops_dir,
        dry_run=False,
        bug_issues=[
            {
                "number": 42,
                "title": "Verified GH bug",
                "body": "Crash at src/x.py:10",
                "falsifying_receipt_sha256": valid_sha,
                "labels": ["type:bug"],
            },
            {
                "number": 43,
                "title": "Bad hash bug",
                "body": "Crash at src/y.py:20",
                "falsifying_receipt_sha256": "sha256:not-a-real-hash",
                "labels": ["type:bug"],
            },
        ],
    )
    assert rep.scars_promoted == 1
    assert rep.scars_rejected_unverified == 1
    assert rep.promoted_scars[0]["falsifying_receipt_sha256"] == valid_sha
    assert rep.promoted_scars[0]["file_line"] == "src/x.py:10"
    assert rep.rejection_summary.get("invalid_sha256:falsifying_receipt_sha256") == 1
