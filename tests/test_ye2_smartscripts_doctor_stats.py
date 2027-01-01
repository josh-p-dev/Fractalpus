"""Behavioral tests for YE-2 (#7563): smartscripts doctor & stats fixes."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.smartscripts.__main__ import _cmd_doctor, _cmd_stats
from fractalpus.smartscripts.dag_executor import get_stats


def test_get_stats_handles_empty_blank_nul_and_corrupt_lines(tmp_path: Path) -> None:
    log = tmp_path / "exec_receipts.jsonl"
    assert get_stats(log)["total_runs"] == 0

    log.write_text("", encoding="utf-8")
    empty_stats = get_stats(log)
    assert empty_stats["total_runs"] == 0
    assert "warning" not in empty_stats

    lines = [
        "",
        "   ",
        "\x00\x00",
        "{not valid json",
        json.dumps([1, 2, 3]),
        json.dumps(
            {
                "success": True,
                "hit_or_miss": "hit",
                "healed": False,
                "fallback_to_system2": False,
                "latency_ms": 12.5,
                "tokens_used": 10,
                "baseline_tokens_saved": 100,
            }
        ),
        json.dumps(
            {
                "execution_mode": "dry_run",
                "success": True,
            }
        ),
        json.dumps(
            {
                "success": False,
                "hit_or_miss": "miss",
                "healed": True,
                "fallback_to_system2": True,
                "latency_ms": 27.5,
                "tokens_used": 5,
                "baseline_tokens_saved": 0,
            }
        ),
    ]
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")

    stats = get_stats(log)
    assert stats["total_runs"] == 2
    assert stats["successful_runs"] == 1
    assert stats["system1_hits"] == 1
    assert stats["heals_performed"] == 1
    assert stats["fallbacks"] == 1
    assert stats["tokens_used"] == 15
    assert stats["baseline_tokens_saved"] == 100
    assert stats["corrupt_lines"] == 2
    assert "skipped 2 corrupt line(s)" in stats["warning"]


def test_cmd_doctor_reads_schema_version_and_entries_or_scripts(
    tmp_path: Path, capsys
) -> None:
    store = tmp_path / "smartscripts"
    store.mkdir()

    # Case 1: CapabilityIndex format (schema_version + entries)
    index_path = store / "capability_index.json"
    index_path.write_text(
        json.dumps(
            {
                "schema_version": "fractalpus.capability_index.v1",
                "entries": {},
            }
        ),
        encoding="utf-8",
    )
    args = argparse.Namespace(store_dir=str(store), sandbox=None, fix=False, dry_run=False, json=True)
    rc = _cmd_doctor(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    cap_idx = payload["capability_index"]
    assert cap_idx["valid_json"] is True
    assert cap_idx["schema"] == "fractalpus.capability_index.v1"
    assert cap_idx["skill_count"] == 0
    assert cap_idx["stale"] is (cap_idx["skill_count"] != payload["skill_count"])

    # Case 2: store_gc / live format (schema_version + scripts)
    index_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "scripts": [{"id": "s1"}],
            }
        ),
        encoding="utf-8",
    )
    rc = _cmd_doctor(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    cap_idx = payload["capability_index"]
    assert cap_idx["schema"] == "1.0"
    assert cap_idx["skill_count"] == 1
    assert cap_idx["stale"] is (cap_idx["skill_count"] != payload["skill_count"])


def test_cmd_stats_emits_store_dir_and_skills_count(tmp_path: Path, capsys) -> None:
    store = tmp_path / "smartscripts"
    store.mkdir()
    args = argparse.Namespace(store_dir=str(store), sandbox=None, json=True)
    rc = _cmd_stats(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["store_dir"] == str(store)
    assert isinstance(payload["skills_count"], int)
    assert payload["skills_count"] >= 0
    assert payload["total_runs"] == 0
