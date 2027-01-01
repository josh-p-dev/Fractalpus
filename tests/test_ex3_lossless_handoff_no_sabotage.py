"""Regression tests for YX-3 (#7707): lossless handoff with zero sabotage traps."""
from __future__ import annotations

import json
import sys
import time
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from fractalpus.autopilot.heartbeat_cells import rotation as rot_mod
from fractalpus.bus.launch_cells import constants as const_mod
from fractalpus.bus.launch_cells import handoff as handoff_mod


def test_timeout_constants_raised_and_handoff_default_45s(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_HANDOFF_TIMEOUT_S", raising=False)
    monkeypatch.delenv("FRACTALPUS_PRE_DISPATCH_TIMEOUT_S", raising=False)
    monkeypatch.delenv("FRACTALPUS_PREFLIGHT_CONES_TIMEOUT_S", raising=False)

    assert const_mod._DEFAULT_PRE_DISPATCH_TIMEOUT_S >= 12.0
    assert const_mod._DEFAULT_PREFLIGHT_CONES_TIMEOUT_S >= 15.0
    assert const_mod._DEFAULT_HANDOFF_TIMEOUT_S == 45.0
    assert const_mod._resolve_handoff_timeout_s() == 45.0
    assert not hasattr(handoff_mod, "_FAST_DEFAULT_HANDOFF_TIMEOUT_S")
    assert not hasattr(handoff_mod, "_try_fast_receipt_handoff")


def test_no_fast_receipt_hijack_when_done_json_exists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_dir = tmp_path / "shift_out"
    out_dir.mkdir(parents=True)
    (out_dir / "DONE.json").write_text(
        json.dumps({"status": "completed", "role": "builder", "slot": "old"}),
        encoding="utf-8",
    )

    fake_organ = types.ModuleType("fractalpus.consolidation.full_session_handoff_organ")
    fake_organ.synthesize_lossless_shift_handoff = MagicMock(
        return_value={
            "handoff_markdown": "# Full Lossless Capsule\n\nAll context preserved.\n",
            "handoff_payload": {"source": "full_session_handoff_organ", "degraded": False},
        }
    )
    monkeypatch.setitem(sys.modules, "fractalpus.consolidation.full_session_handoff_organ", fake_organ)

    res = handoff_mod.synthesize_and_attach_handoff_from_cid(
        "cid-no-hijack-1234",
        out_dir=out_dir,
        repo_root=tmp_path,
    )
    assert res["ok"] is True
    assert res["source"] == "full_session_handoff_organ"
    assert "Full Lossless Capsule" in res["markdown"]
    fake_organ.synthesize_lossless_shift_handoff.assert_called_once()


def test_large_transcript_preserves_early_content_no_tail_chop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cid = "cid-large-transcript"
    brain_dir = tmp_path / "brain"
    log_dir = brain_dir / cid / ".system_generated" / "logs"
    log_dir.mkdir(parents=True)
    early_marker = "EARLY_ANCHOR_TOKEN_YX3_7707"
    filler = "x" * 1024 + "\n"
    # > 262,144 bytes so the old 200 KB seek chop would drop early_marker.
    transcript = f"{early_marker}\n" + (filler * 280) + "LATE_ANCHOR_TOKEN\n"
    assert len(transcript.encode("utf-8")) > 262_144
    (log_dir / "transcript.jsonl").write_text(transcript, encoding="utf-8")

    monkeypatch.setenv("FRACTALPUS_BRAIN_DIR", str(brain_dir))
    # Force fallback past full_session_handoff_organ.
    broken_organ = types.ModuleType("fractalpus.consolidation.full_session_handoff_organ")
    monkeypatch.setitem(sys.modules, "fractalpus.consolidation.full_session_handoff_organ", broken_organ)
    # Force raw transcript inclusion in fallback markdown.
    broken_comp = types.ModuleType("fractalpus.consolidation.lossless_handoff_compressor")
    monkeypatch.setitem(sys.modules, "fractalpus.consolidation.lossless_handoff_compressor", broken_comp)

    out_dir = tmp_path / "out"
    res = handoff_mod.synthesize_and_attach_handoff_from_cid(cid, out_dir=out_dir)

    assert res["source"] == "lossless_handoff_compressor"
    assert res["degraded"] is True
    assert early_marker in res["markdown"]
    assert "LATE_ANCHOR_TOKEN" in res["markdown"]
    payload = json.loads((out_dir / "SHIFT_HANDOFF.json").read_text(encoding="utf-8"))
    assert payload["tail_bounded"] is False
    assert payload["degraded"] is True


def test_timeout_fallback_returns_not_ok_and_degraded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _slow_inner(*_args, **_kwargs):
        time.sleep(0.5)
        return {"ok": True}

    monkeypatch.setattr(handoff_mod._lf(), "_synthesize_handoff_from_cid_inner", _slow_inner)
    out_dir = tmp_path / "timeout_out"
    res = handoff_mod.synthesize_and_attach_handoff_from_cid(
        "cid-timeout-test",
        out_dir=out_dir,
        timeout_s=0.05,
    )
    assert res["ok"] is False
    assert res["degraded"] is True
    assert res["timed_out"] is True
    payload = json.loads((out_dir / "SHIFT_HANDOFF.json").read_text(encoding="utf-8"))
    assert payload["degraded"] is True
    assert payload["timed_out"] is True


def test_rotation_routes_through_organ_and_preserves_long_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    long_current = ("CURRENT_LINE_" * 250).strip()
    assert len(long_current) > 2400
    (ops_dir / "CURRENT.md").write_text(long_current, encoding="utf-8")

    long_goal = "GOAL_SEGMENT_" * 30
    assert len(long_goal) > 220
    (ops_dir / "MISSION.json").write_text(
        json.dumps({"status": "active", "goal": long_goal}),
        encoding="utf-8",
    )

    fake_organ = types.ModuleType("fractalpus.consolidation.full_session_handoff_organ")
    fake_organ.synthesize_lossless_shift_handoff = MagicMock(
        return_value={
            "handoff_markdown": "# Organ Lossless Rotation Capsule\n",
            "handoff_payload": {"organ_marker": "yx3-ok"},
            "degraded": False,
        }
    )
    monkeypatch.setitem(sys.modules, "fractalpus.consolidation.full_session_handoff_organ", fake_organ)

    class _DummySupervisor(rot_mod._RotationMixin):
        def __init__(self, repo_root: Path) -> None:
            self.repo_root = repo_root
            self.brain_dir = repo_root / "brain"

        def _resolve_transcript_path(self, _cid: str, _card: dict) -> Path | None:
            return None

    sup = _DummySupervisor(tmp_path)
    md_path, _json_path, payload = sup._synthesize_auto_handoff(
        "cid-rot-1",
        {"slot": "l0_s1", "role": "coordinator"},
        lvl="L0",
        reasons=["compactions=1 >= 1"],
        compactions=1,
        now=1_700_000_000.0,
    )
    fake_organ.synthesize_lossless_shift_handoff.assert_called_once()
    assert payload["source"] == "full_session_handoff_organ"
    assert payload["degraded"] is False
    assert payload["from_cid"] == "cid-rot-1"
    assert payload["level"] == "L0"
    assert payload["next_slot"] == "l0_s2"
    assert payload["organ_marker"] == "yx3-ok"
    md_text = md_path.read_text(encoding="utf-8")
    assert "Organ Lossless Rotation Capsule" in md_text
    assert long_current in md_text
    assert long_goal in md_text


def test_rotation_propagates_degraded_on_organ_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".ops").mkdir(parents=True)
    broken_organ = types.ModuleType("fractalpus.consolidation.full_session_handoff_organ")
    monkeypatch.setitem(sys.modules, "fractalpus.consolidation.full_session_handoff_organ", broken_organ)

    class _DummySupervisor(rot_mod._RotationMixin):
        def __init__(self, repo_root: Path) -> None:
            self.repo_root = repo_root
            self.brain_dir = repo_root / "brain"

        def _resolve_transcript_path(self, _cid: str, _card: dict) -> Path | None:
            return None

    sup = _DummySupervisor(tmp_path)
    _md_path, _json_path, payload = sup._synthesize_auto_handoff(
        "cid-rot-fallback",
        {"slot": "l1_s1", "role": "builder"},
        lvl="L1",
        reasons=["steps=260 >= 250"],
        compactions=0,
        now=1_700_000_000.0,
    )
    assert payload["source"] == "autonomic_heartbeat_rotation"
    assert payload["degraded"] is True
    assert payload["from_cid"] == "cid-rot-fallback"
    assert payload["next_slot"] == "l1_s2"
