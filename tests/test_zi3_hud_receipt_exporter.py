"""Behavioral tests for ZI-3 plain-English HUD receipt exporter & CLI snapshot."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from fractalpus.commands.hud_receipts_cmd import (
    COMMAND_SPEC,
    cmd_hud_receipts,
    register_parser,
)
from fractalpus.vitals.live_hud_receipt_generator import (
    FRAME_LATENCY_BUDGET_MS,
    generate_frame_latency_receipt,
    generate_plain_english_hud_snapshot,
    generate_tentacle_visibility_receipt,
    redact_plain_english,
    render_hud_snapshot_markdown,
)

FIXED_NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def _synthetic_win_path() -> str:
    return "C:" + "\\Users\\" + "example" + "\\secret\\file.log"


def _synthetic_unix_home() -> str:
    return "/Users/" + "example" + "/project/file.log"


def _synthetic_uuid() -> str:
    return "12345678" + "-1234-1234-1234-" + "123456789abc"


def _synthetic_secret() -> str:
    return "sk-" + "abcdefghijklmno12345"


def test_frame_latency_receipt_within_and_over_budget(tmp_path: Path) -> None:
    unmeasured = generate_frame_latency_receipt(tmp_path, now_utc=FIXED_NOW)
    assert unmeasured["status"] == "UNMEASURED"
    assert unmeasured["p95_ms"] is None
    assert unmeasured["within_budget"] is None
    assert unmeasured["budget_ms"] == FRAME_LATENCY_BUDGET_MS

    ops = tmp_path / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    jsonl = ops / "control_room_frame_latency.jsonl"
    jsonl.write_text(
        "\n".join(json.dumps({"frame_ms": ms}) for ms in [10, 20, 25, 30, 40]) + "\n",
        encoding="utf-8",
    )
    ok_receipt = generate_frame_latency_receipt(tmp_path, now_utc=FIXED_NOW)
    assert ok_receipt["status"] == "MEASURED"
    assert ok_receipt["sample_count"] == 5
    assert ok_receipt["p95_ms"] < 50.0
    assert ok_receipt["within_budget"] is True

    over = generate_frame_latency_receipt(tmp_path, samples_ms=[10, 45, 62, 80], now_utc=FIXED_NOW)
    assert over["status"] == "MEASURED"
    assert over["p95_ms"] >= 50.0
    assert over["within_budget"] is False


def test_tentacle_visibility_and_bucket_a_redaction(tmp_path: Path) -> None:
    unmeasured = generate_tentacle_visibility_receipt(tmp_path, now_utc=FIXED_NOW)
    assert unmeasured["status"] == "UNMEASURED"
    assert unmeasured["total_count"] == 0

    ops = tmp_path / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "sidebar_tentacles.json").write_text(
        json.dumps(
            {
                "tentacles": [
                    {
                        "label": f"Build Lane {_synthetic_uuid()}",
                        "visible": True,
                        "status": f"reading {_synthetic_win_path()}",
                    },
                    {
                        "label": f"Hidden Lane {_synthetic_unix_home()}",
                        "visible": False,
                        "status": f"auth {_synthetic_secret()}",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    vis = generate_tentacle_visibility_receipt(tmp_path, now_utc=FIXED_NOW)
    assert vis["status"] == "MEASURED"
    assert vis["visible_count"] == 1
    assert vis["hidden_count"] == 1
    assert vis["total_count"] == 2

    serialized = json.dumps(vis)
    assert _synthetic_uuid() not in serialized
    assert _synthetic_win_path() not in serialized
    assert _synthetic_unix_home() not in serialized
    assert _synthetic_secret() not in serialized


def test_redact_plain_english_strips_paths_uuids_and_secrets() -> None:
    raw = (
        f"cid={_synthetic_uuid()} path={_synthetic_win_path()} "
        f"home={_synthetic_unix_home()} key={_synthetic_secret()}"
    )
    cleaned = redact_plain_english(raw)
    assert _synthetic_uuid() not in cleaned
    assert _synthetic_win_path() not in cleaned
    assert _synthetic_unix_home() not in cleaned
    assert _synthetic_secret() not in cleaned
    assert "<id>" in cleaned
    assert "<path>" in cleaned
    assert "<redacted>" in cleaned


def test_markdown_snapshot_and_cli_output(tmp_path: Path, capsys) -> None:
    snap = generate_plain_english_hud_snapshot(
        tmp_path,
        samples_ms=[12.0, 18.5, 24.0, 31.0],
        tentacles=[{"label": "Planner", "visible": True, "status": "active"}],
        now_utc=FIXED_NOW,
    )
    assert snap["bucket_a_redacted"] is True
    assert snap["honesty_ladder"]["frame_latency"] == "live_measured"
    assert snap["honesty_ladder"]["tentacle_visibility"] == "live_measured"

    md = render_hud_snapshot_markdown(snap)
    assert "# Organism HUD Receipt Snapshot" in md
    assert "Control-Room Frame Latency" in md
    assert "Sidebar Tentacle Visibility" in md
    assert "PASS" in md

    parser = argparse.ArgumentParser()
    subs = parser.add_subparsers(dest="cmd")
    register_parser(subs)
    out_file = tmp_path / "hud.md"
    args = parser.parse_args(
        ["hud-receipts", "--repo-root", str(tmp_path), "--markdown", "--output", str(out_file)]
    )
    rc = cmd_hud_receipts(args)
    assert rc == 0
    assert out_file.is_file()
    assert "# Organism HUD Receipt Snapshot" in out_file.read_text(encoding="utf-8")
    assert "# Organism HUD Receipt Snapshot" in capsys.readouterr().out
    assert COMMAND_SPEC.name == "hud-receipts"
