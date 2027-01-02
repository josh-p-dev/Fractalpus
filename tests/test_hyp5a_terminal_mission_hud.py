"""Tests for [HYP-5A] (#9618) Plain-English Live Terminal Mission Control HUD."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.commands import hud_cmd, scan_command_manifest
from fractalpus.commands.hud_cmd import collect_hud_snapshot, render_hud_text

_FORBIDDEN_ETA_TOKENS = ("ETA", "remaining_seconds", "estimated_time")


def _assert_no_eta_tokens(text: str) -> None:
    for token in _FORBIDDEN_ETA_TOKENS:
        assert token not in text, f"Forbidden token {token!r} found in output/source"


def test_self_registers_via_command_spec() -> None:
    assert hud_cmd.COMMAND_SPEC.name == "hud"
    assert hud_cmd.COMMAND_SPEC.register_parser is hud_cmd.register_parser
    assert hud_cmd.COMMAND_SPEC.handler is hud_cmd.cmd_hud
    manifest = scan_command_manifest()
    assert manifest.get("hud") == "hud_cmd"


def test_empty_repo_without_ops_dir(tmp_path: Path) -> None:
    snap = collect_hud_snapshot(tmp_path)
    assert snap["ok"] is True
    assert snap["active_lanes"] == []
    assert snap["merged_prs"] == 0
    assert snap["savings"]["tokens_saved"] == 0
    assert snap["health_hint"]
    assert snap["elapsed_ms"] < 1000.0
    assert snap.get("warnings")

    rendered = render_hud_text(snap)
    assert "Mission Control HUD" in rendered
    assert "Active lanes: 0" in rendered
    _assert_no_eta_tokens(rendered)


def test_empty_initialized_ops_dir(tmp_path: Path) -> None:
    (tmp_path / ".ops" / "shifts" / "active").mkdir(parents=True)
    snap = collect_hud_snapshot(tmp_path)
    assert snap["ok"] is True
    assert snap["active_lanes"] == []
    assert snap["merged_prs"] == 0
    assert "warnings" not in snap
    assert "idle and healthy" in snap["health_hint"].lower()
    assert snap["elapsed_ms"] < 1000.0


def test_populated_ops_dir(tmp_path: Path) -> None:
    active_dir = tmp_path / ".ops" / "shifts" / "active"
    active_dir.mkdir(parents=True)
    (active_dir / "lane-1.json").write_text(
        json.dumps(
            {
                "conversation_id": "lane-1111",
                "level": "L3",
                "role": "builder",
                "status": "active",
                "issue": 9618,
                "epic": 9616,
            }
        ),
        encoding="utf-8",
    )
    (active_dir / "lane-done.json").write_text(
        json.dumps(
            {
                "conversation_id": "lane-done",
                "level": "L3",
                "role": "builder",
                "status": "completed",
            }
        ),
        encoding="utf-8",
    )
    shifts_dir = tmp_path / ".ops" / "shifts"
    (shifts_dir / "lane-2.json").write_text(
        json.dumps(
            {
                "lane_id": "lane-2222",
                "level": "L1",
                "role": "epic_lead",
                "status": "running",
            }
        ),
        encoding="utf-8",
    )
    (shifts_dir / "lane-old.json").write_text(
        json.dumps(
            {
                "lane_id": "lane-old",
                "status": "retired",
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / ".ops" / "merged_prs.json").write_text(
        json.dumps({"merged_prs": 7}),
        encoding="utf-8",
    )
    (tmp_path / ".ops" / "capability_ledger.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "organ": "smartscript",
                        "effective": True,
                        "tokens_saved": 1200,
                        "usd_saved": 0.0125,
                        "cache_hit": True,
                    }
                ),
                json.dumps(
                    {
                        "organ": "router",
                        "effective": False,
                        "tokens_saved": 300,
                        "usd_saved": 0.0025,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    snap = collect_hud_snapshot(tmp_path)
    assert snap["ok"] is True
    assert len(snap["active_lanes"]) == 2
    ids = {lane["id"] for lane in snap["active_lanes"]}
    assert ids == {"lane-1111", "lane-2222"}
    assert snap["merged_prs"] == 7
    assert snap["savings"]["tokens_saved"] == 1500
    assert snap["savings"]["usd_saved"] == 0.015
    assert snap["savings"]["invoked"] == 2
    assert snap["savings"]["effective"] == 1
    assert snap["savings"]["cache_hits"] == 1
    assert "warnings" not in snap
    assert "2 active lane" in snap["health_hint"]
    assert snap["elapsed_ms"] < 1000.0

    rendered = render_hud_text(snap)
    assert "Active lanes: 2" in rendered
    assert "1,500 tokens" in rendered
    assert "Merged PRs (cached): 7" in rendered
    _assert_no_eta_tokens(rendered)


def test_corrupt_ops_files_degrade_gracefully(tmp_path: Path) -> None:
    active_dir = tmp_path / ".ops" / "shifts" / "active"
    active_dir.mkdir(parents=True)
    (active_dir / "bad.json").write_text("{not valid json", encoding="utf-8")
    (active_dir / "array.json").write_text("[1, 2, 3]", encoding="utf-8")
    (tmp_path / ".ops" / "merged_prs.json").write_text("oops", encoding="utf-8")
    (tmp_path / ".ops" / "capability_ledger.jsonl").write_text(
        '{"effective": true, "tokens_saved": 50}\n{broken\n',
        encoding="utf-8",
    )

    snap = collect_hud_snapshot(tmp_path)
    assert snap["ok"] is True
    assert snap["active_lanes"] == []
    assert snap["merged_prs"] == 0
    assert snap["savings"]["tokens_saved"] == 50
    warnings = snap.get("warnings") or []
    assert len(warnings) >= 3
    assert "degraded" in snap["health_hint"].lower()

    rendered = render_hud_text(snap)
    assert "Warnings" in rendered
    _assert_no_eta_tokens(rendered)


def test_live_cli_subprocess_json(tmp_path: Path) -> None:
    (tmp_path / ".ops" / "shifts" / "active").mkdir(parents=True)
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "hud", "--json", "--repo", str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert "active_lanes" in payload
    assert "savings" in payload
    assert "health_hint" in payload
    assert "elapsed_ms" in payload
    assert payload["elapsed_ms"] < 1000.0
    _assert_no_eta_tokens(proc.stdout)


def test_source_has_no_forbidden_eta_tokens() -> None:
    source = Path(hud_cmd.__file__).read_text(encoding="utf-8")
    _assert_no_eta_tokens(source)
