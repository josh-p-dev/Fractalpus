"""Behavioral tests for V16 Surface B: Shift Handoff & Rotation Construction Alignment (#3726)."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.autopilot.heartbeat_cells import rotation as rotation_mod
from fractalpus.bus import retire as retire_mod
from fractalpus.supervisor import lifecycle as lifecycle_mod

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_pcp_hook():
    hook_path = _REPO_ROOT / "hooks" / "pcp_recovery_hook.py"
    spec = importlib.util.spec_from_file_location("pcp_recovery_hook_test_b", hook_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pcp_recovery_hook_test_b"] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


# ---------------------------------------------------------------------------
# Deliverable 1: Purge manual multi-CoS merge-babysitter farm propagation
# ---------------------------------------------------------------------------


def test_shift_handoff_skill_uses_lights_out_autopilot_and_non_recursive_default() -> None:
    skill_path = _REPO_ROOT / "skills" / "shift-handoff" / "SKILL.md"
    text = skill_path.read_text(encoding="utf-8")
    assert "@cos-1..@cos-N" not in text
    assert "fractalpus ship-sharded status" not in text
    assert "fractalpus autopilot" in text
    assert "board_audit_cache.json" in text
    assert "--no-recursive" in text or "recursive=False" in text


# ---------------------------------------------------------------------------
# Deliverable 2: Live Board Truth & Autopilot Health in handoff & ShiftCapsule
# ---------------------------------------------------------------------------


def test_collect_board_and_autopilot_health_fresh_and_stale(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    now = 1_800_000_000.0
    _write_json(
        ops_dir / "board_audit_cache.json",
        {
            "schema": "board_audit_cache.v1",
            "generated_at": "2026-12-28T18:45:00+00:00",
            "generated_at_epoch": now - 120.0,
            "stale_in_progress": 2,
            "starved_mega_epics": 1,
            "total_findings": 17,
            "mega_epic_unlinked_epic": 3,
        },
    )
    _write_json(
        ops_dir / "autopilot_status.json",
        {
            "status": "running",
            "pid": os.getpid(),
            "last_tick_utc": "2026-12-28T18:46:00Z",
            "tick_count": 42,
            "active_subsystems": ["heartbeat", "release_train", "ci_triage"],
        },
    )
    health = lifecycle_mod.collect_board_and_autopilot_health(ops_dir, now_epoch=now, stale_after_sec=3600.0)
    ba = health["board_audit"]
    ap = health["autopilot"]
    assert ba["present"] is True
    assert ba["stale"] is False
    assert ba["age_seconds"] == pytest.approx(120.0, abs=1.0)
    assert ba["stale_in_progress"] == 2
    assert ba["starved_mega_epics"] == 1
    assert ba["total_findings"] == 17
    assert ap["present"] is True
    assert ap["running"] is True
    assert ap["alive"] is True
    assert ap["pid"] == os.getpid()
    assert ap["active_subsystems"] == ["heartbeat", "release_train", "ci_triage"]

    # When cache is older than stale_after_sec, stale flips True.
    stale_health = lifecycle_mod.collect_board_and_autopilot_health(
        ops_dir, now_epoch=now + 7200.0, stale_after_sec=3600.0
    )
    assert stale_health["board_audit"]["stale"] is True


def test_collect_board_and_autopilot_health_missing_or_corrupt(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "board_audit_cache.json").write_text("{not-json", encoding="utf-8")
    health = lifecycle_mod.collect_board_and_autopilot_health(ops_dir)
    assert health["board_audit"]["present"] is False
    assert health["board_audit"]["stale"] is True
    assert health["autopilot"]["present"] is False
    assert health["autopilot"]["running"] is False


def test_lifecycle_rotate_shift_embeds_health_and_tensions(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ops_dir = tmp_path / ".ops"
    now = time.time()
    _write_json(
        ops_dir / "board_audit_cache.json",
        {
            "schema": "board_audit_cache.v1",
            "generated_at": "2026-12-28T18:00:00+00:00",
            "generated_at_epoch": now - 7200.0,  # stale
            "stale_in_progress": 3,
            "starved_mega_epics": 1,
            "total_findings": 50,
            "mega_epic_unlinked_epic": 4,
        },
    )
    handoff_out = tmp_path / "handoff_out"
    rc = lifecycle_mod._run_lifecycle_action(
        action="rotate-shift",
        shift_id="shift-b-test",
        role_level="L1",
        conversation_id="cid-old-1",
        parent_cid="cid-l0",
        trigger_level="yellow",
        trigger_reasons=["steps=210 >= 180"],
        intent="Align Surface B shift handoff",
        next_moves=[],
        manifest="",
        repo_root_arg=str(tmp_path),
        ops_dir_arg=str(ops_dir),
        current_md_arg=str(ops_dir / "CURRENT.md"),
        handoff_out_arg=str(handoff_out),
        no_retire=True,
        dry_run=False,
        recursive=False,
        snapshot_fn=lambda **kw: {
            "collected_utc": "2026-12-28T19:00:00Z",
            "repo_root": str(tmp_path),
            "ops_dir": str(ops_dir),
            "git_head": "abc1234",
            "git_status": "## fix/test",
            "worktrees": [],
            "open_prs": [],
            "open_issues": [],
            "children": [],
            "board_audit": lifecycle_mod.collect_board_and_autopilot_health(ops_dir)["board_audit"],
            "autopilot_health": lifecycle_mod.collect_board_and_autopilot_health(ops_dir)["autopilot"],
        },
        validate_packet_fn=lambda _p, _k: [],
        load_config_fn=lambda _r: {},
        resolve_paths_fn=lambda _r, cfg=None: {"ops_runtime_dir": ".ops", "current_state_path": ".ops/CURRENT.md"},
        resolve_shift_budgets_fn=lambda _r, cfg=None: {"max_current_chars": 4096},
    )
    assert rc == 0
    _ = capsys.readouterr()

    hj = json.loads((handoff_out / "SHIFT_HANDOFF.json").read_text(encoding="utf-8"))
    hm = (handoff_out / "SHIFT_HANDOFF.md").read_text(encoding="utf-8")
    assert hj["board_audit"]["total_findings"] == 50
    assert hj["board_audit"]["stale_in_progress"] == 3
    assert hj["board_audit"]["starved_mega_epics"] == 1
    assert hj["active_state"]["board_audit"]["stale"] is True
    assert hj["autopilot_health"]["running"] is False
    assert any("board" in t.lower() for t in hj["unresolved_tensions"])
    assert any("autopilot" in t.lower() for t in hj["unresolved_tensions"])
    assert "## Live Board & Autopilot Health" in hm
    assert "fractalpus autopilot" in hm
    assert "multi-CoS" in hm or "CoS" in hm


def test_rotation_synthesize_auto_handoff_includes_board_and_autopilot(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _write_json(
        ops_dir / "board_audit_cache.json",
        {
            "schema": "board_audit_cache.v1",
            "generated_at": "2026-12-28T18:50:00+00:00",
            "generated_at_epoch": time.time() - 30.0,
            "stale_in_progress": 0,
            "starved_mega_epics": 0,
            "total_findings": 9,
        },
    )
    _write_json(
        ops_dir / "autopilot_status.json",
        {
            "status": "running",
            "pid": os.getpid(),
            "active_subsystems": ["heartbeat", "release_train"],
        },
    )

    class _DummyRotator(rotation_mod._RotationMixin):
        def __init__(self, root: Path) -> None:
            self.repo_root = root
            self.brain_dir = root / "brain"

        def _resolve_transcript_path(self, _cid: str, _card: dict[str, Any]) -> Path | None:
            return None

    rot = _DummyRotator(tmp_path)
    md_path, json_path, payload = rot._synthesize_auto_handoff(
        "cid-rot-1",
        {"level": "L1", "role": "lead", "slot": "l1_test"},
        lvl="L1",
        reasons=["compactions=1 >= 1"],
        compactions=1,
        now=time.time(),
    )
    assert md_path.is_file()
    assert json_path.is_file()
    assert payload["board_audit"]["total_findings"] == 9
    assert payload["autopilot_health"]["status"] == "running"
    md_text = md_path.read_text(encoding="utf-8")
    assert "## Board & Autopilot Health" in md_text
    assert "`fresh`" in md_text
    assert "cache age: `unknown`" not in md_text
    assert "subsystems=heartbeat, release_train" in md_text
    assert "fractalpus autopilot" in md_text
    assert "manual multi-CoS" in md_text


# ---------------------------------------------------------------------------
# Deliverable 3: cmd_rotate_shift defaults recursive=False & enriches capsule
# ---------------------------------------------------------------------------


def test_bus_cmd_rotate_shift_defaults_non_recursive_and_adds_capsule_invariants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = tmp_path / ".ops"
    _write_json(
        ops_dir / "board_audit_cache.json",
        {
            "schema": "board_audit_cache.v1",
            "generated_at_epoch": time.time() - 15.0,
            "stale_in_progress": 1,
            "starved_mega_epics": 0,
            "total_findings": 12,
        },
    )
    captured: dict[str, Any] = {}

    def _fake_supervisor_rotate(args: Any, **_kw: Any) -> int:
        captured["recursive"] = args.recursive
        captured["archive"] = args.archive
        return 0

    def _fake_capsule(**kw: Any) -> None:
        captured["capsule_invariants"] = kw.get("invariants") or []

    fake_ob = SimpleNamespace(
        org_bus_supervisor=SimpleNamespace(cmd_rotate_shift=_fake_supervisor_rotate),
        normalize_bus_level=lambda x: str(x or "l0").lower(),
        _format_level_display=lambda x: str(x).upper(),
        collect_live_shift_snapshot=lambda **kw: {},
        validate_json_packet=lambda *a, **kw: [],
        call_cs=lambda *a, **kw: {},
        config_loader=SimpleNamespace(
            load_config=lambda _r: {},
            resolve_paths=lambda _r, cfg=None: {},
            resolve_shift_budgets=lambda _r, cfg=None: {},
        ),
        _resolve_shifts_dir_for_manifest=lambda *a, **kw: None,
        _safe_list=lambda x: list(x) if isinstance(x, (list, tuple)) else [],
        emit_shift_memory_rollup=lambda *a, **kw: None,
        _build_and_save_shift_capsule=_fake_capsule,
        export_blind_excerpt_packet=lambda *a, **kw: None,
    )
    monkeypatch.setattr(retire_mod, "resolve_org_bus", lambda: fake_ob)

    # Case 1: recursive=None, auto_archive=False MUST default to recursive=False
    args = argparse.Namespace(
        auto_archive=False,
        no_retire=False,
        archive=None,
        recursive=None,
        dry_run=False,
        ops_dir=str(ops_dir),
        rollup_dir="",
        repo_root=str(tmp_path),
        shift_id="s-nonrec",
        wave_id="w-1",
        intent="test rotation",
        trigger_reason=["steps=200"],
        next_move=["check autopilot"],
        role_level="L1",
        trigger_level="yellow",
        blind_excerpt_queue="",
    )
    rc = retire_mod.cmd_rotate_shift(args)
    assert rc == 0
    assert captured["recursive"] is False
    assert captured["archive"] is True
    inv_texts = [item.get("text", "") for item in captured["capsule_invariants"]]
    assert any("board_audit:" in t and "findings=12" in t for t in inv_texts)
    assert any("autopilot:" in t and "no manual multi-CoS" in t for t in inv_texts)

    # Case 2: explicit recursive=True is respected
    args_rec = argparse.Namespace(**{**vars(args), "recursive": True})
    rc2 = retire_mod.cmd_rotate_shift(args_rec)
    assert rc2 == 0
    assert captured["recursive"] is True


# ---------------------------------------------------------------------------
# Deliverable 4: pcp_recovery_hook rotation health pointer & crisp watches
# ---------------------------------------------------------------------------


def test_pcp_recovery_hook_rotation_health_pointer_and_watch_line(tmp_path: Path) -> None:
    hook = _load_pcp_hook()
    ops_dir = tmp_path / ".ops"
    _write_json(
        ops_dir / "board_audit_cache.json",
        {
            "generated_at_epoch": time.time() - 90.0,
            "total_findings": 50,
            "stale_in_progress": 0,
            "starved_mega_epics": 0,
        },
    )
    _write_json(
        ops_dir / "autopilot_status.json",
        {
            "status": "running",
            "pid": 1234,
            "active_subsystems": ["heartbeat", "release_train", "ci_triage"],
        },
    )
    pointer = hook.format_rotation_health_pointer(tmp_path)
    assert "[ROTATION-CHECK]" in pointer
    assert "findings=50" in pointer
    assert "status=running" in pointer
    assert "pid=1234" in pointer
    assert len(pointer) <= 260

    # Missing files degrade cleanly without raising
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    missing_ptr = hook.format_rotation_health_pointer(empty_root)
    assert "[ROTATION-CHECK]" in missing_ptr
    assert "missing" in missing_ptr or "unknown" in missing_ptr
    assert len(missing_ptr) <= 260
