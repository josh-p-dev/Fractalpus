"""Tests for BH-3B (#9481): plain-English default output in status_cmd & zero_to_swarm_wizard."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from unittest.mock import patch

from fractalpus.commands.status_cmd import cmd_status, format_status_triage_lines
from fractalpus.onboarding.zero_to_swarm_wizard import (
    QuickstartResult,
    format_quickstart_summary,
)

_JARGON_TERMS = ("Degraded organs", "Scar-to-PR Sniper Proposals", "--slot")


def _sample_overlay() -> dict[str, object]:
    return {
        "degraded_organs_count": {
            "live": 1,
            "historical": 2,
            "total_organs": 3,
            "total_records": 4,
        },
        "scar_sniper_proposals": [
            {
                "rank": 1,
                "family": "canary_timeouts",
                "priority": "P0",
                "occurrences": 6,
                "record_count": 2,
                "last_seen": "2027-01-01T00:00:00+00:00",
                "sample": "canary probe timeout",
                "suggested_fix": "Increase timeout backoff or fix flaky probe",
                "title": "Fix recurring canary_timeouts scar (6x)",
                "sniper_command": (
                    'fractalpus bus launch-sniper --slot scar-canary-timeouts '
                    '--title "Fix recurring canary_timeouts scar (6x)"'
                ),
            }
        ],
    }


def _sample_quickstart_result() -> QuickstartResult:
    return QuickstartResult(
        ok=True,
        repo_root="/tmp/demo-repo",
        profile="balanced",
        github_repo="acme/demo-repo",
        non_interactive=True,
        elapsed_ms=123.4,
        written_files=(".ops/fractalpus.json", "AGENTS.md"),
        api_keys={
            "OPENROUTER_API_KEY": {"present": True, "status": "present"},
            "JEV_API_KEY": {"present": False, "status": "missing"},
        },
        activated_organs=("ghost_hands", "smartscripts"),
        arch_map_path=".ops/LIVING_ARCHITECTURE.md",
        arch_fingerprint="abcdef1234567890",
        doctor_ok=True,
        doctor_summary="5 pass, 0 warn, 0 fail",
        first_swarm_hint="fractalpus doctor",
        warnings=(),
    )


def test_status_triage_plain_english_omits_jargon() -> None:
    lines = format_status_triage_lines(_sample_overlay(), verbose=False)
    text = "\n".join(lines)
    for term in _JARGON_TERMS:
        assert term not in text
    assert "Health: 1 active issue needs attention (2 older)" in text
    assert "Suggested quick fixes:" in text
    assert "canary timeouts (seen 6x)" in text
    assert "--verbose" in text


def test_status_triage_all_clear_plain_english() -> None:
    overlay = {
        "degraded_organs_count": {"live": 0, "historical": 2, "total_organs": 2, "total_records": 3},
        "scar_sniper_proposals": [],
    }
    text = "\n".join(format_status_triage_lines(overlay, verbose=False))
    assert "Health: all clear right now (2 older issues resolved or stale)" in text
    for term in _JARGON_TERMS:
        assert term not in text


def test_status_triage_verbose_preserves_technical_telemetry() -> None:
    lines = format_status_triage_lines(_sample_overlay())
    text = "\n".join(lines)
    assert "Degraded organs: live=1 historical=2 (records=4)" in lines[0]
    assert "Scar-to-PR Sniper Proposals:" in text
    assert "--slot scar-canary-timeouts" in text


def test_cmd_status_default_human_uses_plain_english(capsys, tmp_path: Path) -> None:
    args = argparse.Namespace(
        repo=str(tmp_path),
        plugins_dir=None,
        json=False,
        tree=False,
        swarm=False,
        verbose=False,
        summary=False,
        watch=False,
        interval=None,
        shifts_dir=None,
        native=False,
        fast=False,
    )
    with (
        patch("fractalpus.mission_control.tui.run_snapshot", return_value=0),
        patch(
            "fractalpus.commands.status_cmd.build_status_triage_overlay",
            return_value=_sample_overlay(),
        ),
    ):
        rc = cmd_status(args)
    assert rc == 0
    out = capsys.readouterr().out
    for term in _JARGON_TERMS:
        assert term not in out
    assert "Suggested quick fixes:" in out


def test_cmd_status_json_preserves_structured_fields(capsys, tmp_path: Path) -> None:
    args = argparse.Namespace(
        repo=str(tmp_path),
        plugins_dir=None,
        json=True,
        tree=False,
        swarm=False,
        verbose=False,
        summary=False,
        watch=False,
        interval=None,
        shifts_dir=None,
        native=False,
        fast=False,
    )
    overlay = _sample_overlay()
    overlay["operator_status"] = {"ok": True}
    with (
        patch(
            "fractalpus.commands.status_cmd.get_cli_module",
            return_value=type("_Cli", (), {"_collect_status": staticmethod(lambda **_: {"ok": True})})(),
        ),
        patch(
            "fractalpus.commands.status_cmd.build_status_triage_overlay",
            return_value=overlay,
        ),
    ):
        rc = cmd_status(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert "scar_sniper_proposals" in payload
    assert "degraded_organs_count" in payload
    assert "operator_status" in payload


def test_quickstart_summary_default_vs_verbose_and_to_dict() -> None:
    result = _sample_quickstart_result()

    default_text = format_quickstart_summary(result)
    for term in _JARGON_TERMS:
        assert term not in default_text
    assert "123.4 ms" not in default_text
    assert "fingerprint:" not in default_text
    assert "ghost_hands" not in default_text
    assert "Features   : 2 enabled" in default_text
    assert "OPENROUTER_API_KEY: set" in default_text
    assert "JEV_API_KEY: not set" in default_text

    verbose_text = format_quickstart_summary(result, verbose=True)
    assert "123.4 ms" in verbose_text
    assert "fingerprint: abcdef123456" in verbose_text
    assert "ghost_hands, smartscripts" in verbose_text
    assert "Mode       : non-interactive" in verbose_text

    data = result.to_dict()
    assert data["elapsed_ms"] == 123.4
    assert data["arch_fingerprint"] == "abcdef1234567890"
    assert data["activated_organs"] == ["ghost_hands", "smartscripts"]
