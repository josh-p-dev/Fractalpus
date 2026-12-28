"""Targeted tests for V16-4: 100x Agentic Horizon & Sub-Second Bus/Retire."""
from __future__ import annotations

import json
import pathlib
import time
from types import SimpleNamespace

from fractalpus.bus import launch as bus_launch
from fractalpus.bus import reap_orphans as bus_reap
from fractalpus.bus import retire as bus_retire
from fractalpus.rsi import consult as rsi_consult


def test_consult_filters_autophagy_scars_for_coordinators_and_deduplicates(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    scars = {
        "scars": [
            {
                "id": "scar-autophagy-literal-drift-01",
                "title": "Literal drift in constant import",
                "tags": ["coordinator", "l0"],
                "active": True,
            },
            {
                "id": "scar-already-shown",
                "title": "Already shown scar for coordinator",
                "tags": ["coordinator", "l0"],
                "active": True,
            },
            {
                "id": "scar-real-coord-issue",
                "title": "Coordinator merge lock hygiene",
                "tags": ["coordinator", "l0"],
                "active": True,
            },
        ]
    }
    (ops_dir / "graveyard_scars_index.json").write_text(json.dumps(scars), encoding="utf-8")

    res = rsi_consult.consult_context(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        slot="l0-shift-12",
        level="L0",
        role="coordinator",
        brief_text="Coordinate merge lock hygiene; note [scar-already-shown]",
        use_cache=False,
    )
    block = res["prompt_block"]
    assert "scar-autophagy-literal-drift-01" not in block
    assert "scar-already-shown" not in block
    assert "scar-real-coord-issue" in block
    assert len(block) <= rsi_consult.DEFAULT_CONSULT_MAX_CHARS


def test_consult_caps_smartscripts_by_relevance(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    ss_dir = ops_dir / "smartscripts"
    ss_dir.mkdir(parents=True)
    scripts = {
        "scripts": [
            {"id": f"script-{i}", "name": f"script-{i}", "description": f"bus retire helper {i}", "tags": ["bus"]}
            for i in range(15)
        ]
    }
    (ss_dir / "capability_index.json").write_text(json.dumps(scripts), encoding="utf-8")

    res = rsi_consult.consult_context(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        slot="sniper-1",
        level="L3",
        role="builder",
        brief_text="bus retire helper",
        use_cache=False,
    )
    ss_section = res["sections"]["smartscripts"]
    bullet_lines = [ln for ln in ss_section.splitlines() if ln.startswith("- ")]
    assert 1 <= len(bullet_lines) <= 4


def test_launch_suppresses_auto_overlay_for_l0_coordinator(tmp_path: pathlib.Path) -> None:
    called = {"overlay": False}

    def _fake_resolve_ov(**kwargs):
        called["overlay"] = True
        return ({"role": "builder", "instructions": "Act as read-only L3 architect for polyglot-swe-squad"}, "persona_vane")

    fake_ob = SimpleNamespace(
        _resolve_auto_specialist_overlay=_fake_resolve_ov,
        _load_verified_capsule_injection=None,
    )
    bound, meta, eff_ov, auto_id = bus_launch._bind_pre_dispatch_context(
        fake_ob,
        prompt_text="Own V16-4 portfolio",
        slot="l0-s12",
        level="L0",
        role="coordinator",
        norm_bus_lvl="l0",
        task_family="general",
        tags=[],
        title="[L0] Shift 12",
        owned_globs=[],
        resolved_cwd=tmp_path,
        ops_dir=tmp_path / ".ops",
    )
    assert called["overlay"] is False
    assert eff_ov is None
    assert auto_id == ""
    assert meta.get("overlay_suppressed_for_coordinator") is True
    assert "polyglot-swe-squad" not in bound
    assert "### Coordinator CLI Instinct Card" in bound
    assert "fractalpus bus tidy" in bound


def test_retire_tail_seek_gear_and_archive_card_and_slim_output(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    ledger = ops_dir / "routing_ledger.jsonl"
    # Write > 300KB of padding + matching entry at tail
    with ledger.open("w", encoding="utf-8") as fh:
        pad = json.dumps({"receipt_id": "old", "active_gear": "low", "pad": "x" * 500}) + "\n"
        for _ in range(700):
            fh.write(pad)
        fh.write(json.dumps({"receipt_id": "rcpt-tail-1", "conversation_id": "cid-1", "active_gear": "overdrive"}) + "\n")

    t0 = time.perf_counter()
    gear = bus_retire._resolve_active_gear(
        "cid-1",
        {"routing_receipt_id": "rcpt-tail-1"},
        {},
        ops_dir,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert gear == "overdrive"
    assert elapsed_ms < 500.0

    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)
    card_path = shifts_dir / "cid-1.json"
    card_path.write_text(json.dumps({"conversation_id": "cid-1", "retired": True}), encoding="utf-8")
    moved = bus_retire._archive_retired_card_files(shifts_dir, ["cid-1"])
    assert len(moved) == 1
    assert not card_path.exists()
    assert (shifts_dir / "archive" / "cid-1.json").is_file()

    slim = bus_retire._slim_retire_output(
        {
            "conversation_id": "cid-1",
            "retired": True,
            "archived": True,
            "new_title": "[SHIFT-ENDED] cid-1",
            "retired_utc": "2026-12-28T18:40:00Z",
            "post_retire": {
                "ok": True,
                "retired_count": 1,
                "budget_settled": ["res-1"],
                "huge_nested_blob": {"a": "x" * 4000},
            },
        }
    )
    assert slim["post_retire_ok"] is True
    assert "huge_nested_blob" not in json.dumps(slim)
    assert len(json.dumps(slim)) < 400


def test_reap_orphans_archives_retired_cards_into_shifts_archive(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True)
    old_card = shifts_dir / "old-retired-1.json"
    old_card.write_text(
        json.dumps(
            {
                "conversation_id": "old-retired-1",
                "level": "L3",
                "status": "retired",
                "retired": True,
                "archived": True,
                "retired_utc": "2020-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    res = bus_reap._prune_retired_shift_cards([shifts_dir], max_age_hours=1.0, dry_run=False)
    assert len(res["pruned_cards"]) == 1
    assert not old_card.exists()
    assert (shifts_dir / "archive" / "old-retired-1.json").is_file()
