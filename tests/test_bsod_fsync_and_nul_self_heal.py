"""Behavioral tests for BSOD/power-loss crash-safe fsync and all-NUL self-heal (#4986)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from fractalpus import local_self_upgrade

_HOOKS_DIR = Path(__file__).resolve().parents[1] / "hooks"
if str(_HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(_HOOKS_DIR))

import shift_staleness_guard as ssg


def test_copy_file_durable_fsyncs_real_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "src.py"
    dst = tmp_path / "nested" / "dst.py"
    src.write_text("print('ok')\n", encoding="utf-8")

    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def _spy_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(local_self_upgrade.os, "fsync", _spy_fsync)
    out = local_self_upgrade._copy_file_durable(src, dst)

    assert Path(out) == dst
    assert dst.read_text(encoding="utf-8") == "print('ok')\n"
    assert len(fsync_calls) == 1


def test_tree_has_nul_text_files_detects_corruption_and_skips_runtime_ops(tmp_path: Path) -> None:
    (tmp_path / "hooks").mkdir()
    (tmp_path / "hooks" / "good.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "plugin.json").write_text('{"version": "1.0.0"}\n', encoding="utf-8")
    # Runtime state dir (.ops) must be skipped by the plugin NUL canary.
    (tmp_path / ".ops").mkdir()
    (tmp_path / ".ops" / "state.json").write_bytes(b"\x00" * 256)

    assert local_self_upgrade._tree_has_nul_text_files(tmp_path) == []

    # Inject post-BSOD NUL-filled .py and .json files into the plugin tree.
    (tmp_path / "hooks" / "corrupt.py").write_bytes(b"\x00" * 512)
    (tmp_path / "fractalpus.config.json").write_bytes(b"\x00" * 128)
    corrupted = local_self_upgrade._tree_has_nul_text_files(tmp_path)
    assert corrupted == ["fractalpus.config.json", "hooks/corrupt.py"]


def test_activate_staged_in_place_fallback_rolls_back_on_nul_corrupted_staged_file(
    tmp_path: Path,
) -> None:
    live = tmp_path / "fractalpus"
    staged = tmp_path / "fractalpus.staged"
    (live / "hooks").mkdir(parents=True)
    (live / "hooks" / "ok.py").write_text("VALUE = 'good'\n", encoding="utf-8")
    (staged / "hooks").mkdir(parents=True)
    (staged / "hooks" / "ok.py").write_bytes(b"\x00" * 256)

    def _verify(candidate: Path) -> bool:
        return not local_self_upgrade._tree_has_nul_text_files(candidate)

    with pytest.raises(OSError, match="post-swap hook canary failed"):
        local_self_upgrade._activate_staged_in_place_fallback(staged, live, _verify)

    # Live slot must be rolled back to the clean pre-swap bytes.
    assert (live / "hooks" / "ok.py").read_text(encoding="utf-8") == "VALUE = 'good'\n"


def test_shift_staleness_atomic_write_fsyncs_before_replace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / ".fractalpus_shift_state.json"
    events: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def _spy_fsync(fd: int) -> None:
        events.append("fsync")
        real_fsync(fd)

    def _spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        events.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(ssg.os, "fsync", _spy_fsync)
    monkeypatch.setattr(ssg.os, "replace", _spy_replace)

    ssg._atomic_write(target, {"cid-1": {"max_steps": 7, "last_zone": "green"}})

    assert events == ["fsync", "replace"]
    assert json.loads(target.read_text(encoding="utf-8"))["cid-1"]["max_steps"] == 7


def test_shift_staleness_all_nul_self_heals_while_non_nul_corrupt_stays_fail_closed(
    tmp_path: Path,
) -> None:
    state_file = tmp_path / "scratch" / ".fractalpus_shift_state.json"
    state_file.parent.mkdir(parents=True)

    # Exact post-BSOD NTFS unwritten-extent signature: pure all-NUL bytes.
    state_file.write_bytes(b"\x00" * 640)
    assert ssg._load_state_file(state_file) == {}

    # Non-NUL malformed/tampered JSON MUST still fail closed with ValueError.
    for bad_bytes in (b"{bad", b"\x00{bad", b"[]", b"\xff\xfe"):
        state_file.write_bytes(bad_bytes)
        with pytest.raises(ValueError):
            ssg._load_state_file(state_file)

    # End-to-end _evaluate_shift recovery from all-NUL state + healthy transcript.
    state_file.write_bytes(b"\x00" * 555)
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text('{"role":"user","content":"hello"}\n', encoding="utf-8")
    payload = {
        "conversationId": "cid-bsod-4986",
        "artifactDirectoryPath": str(tmp_path),
        "transcriptPath": str(transcript),
        "initialNumSteps": 12,
        "cwd": str(tmp_path),
    }
    zone, reasons, _eff_level, _degraded = ssg._evaluate_shift(payload)
    assert zone == "green", f"expected green, got {zone} ({reasons})"
    repaired = json.loads(state_file.read_text(encoding="utf-8"))
    assert repaired["cid-bsod-4986"]["max_steps"] == 12
