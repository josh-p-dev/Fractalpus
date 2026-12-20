"""Tests for Tier-3 JevVisualPyramid mount in VisualQaEngine (w18o)."""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cul import JevVisualPyramid
from fractalpus.cul.errors import KillSwitchError
from fractalpus.cul.visual_qa_engine import VisualQaEngine, run_visual_qa


def _make_minimal_png(path: Path, width: int = 32, height: int = 32) -> Path:
    """Write a minimal valid 8-bit RGB PNG without external dependencies."""
    raw = b"".join(b"\x00" + (b"\x20\x40\x80" * width) for _ in range(height))

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw))
        + _chunk(b"IEND", b"")
    )
    path.write_bytes(png_bytes)
    return path


def test_visual_qa_engine_defaults_to_jev_pyramid(tmp_path: Path) -> None:
    db_path = tmp_path / "cul.db"
    with VisualQaEngine(db_path=db_path) as engine:
        assert engine.vision_mode == "jev-pyramid"
        assert isinstance(engine.vision_pyramid, JevVisualPyramid)
        assert engine.router.vision_handler == engine._handle_tier3


def test_kill_switch_fail_closed_never_invokes_vision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = False

    def _should_not_run(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal called
        called = True
        return {"found": True}

    monkeypatch.setenv("FRACTALPUS_CUL_KILL_SWITCH", "1")
    png_path = _make_minimal_png(tmp_path / "target.png")
    svg_path = tmp_path / "target.svg"
    svg_path.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"></svg>', encoding="utf-8")

    with pytest.raises(KillSwitchError):
        run_visual_qa(svg_path, db_path=tmp_path / "cul.db")

    pyramid = JevVisualPyramid(ask_pack_fn=_should_not_run)
    with VisualQaEngine(
        db_path=tmp_path / "cul2.db",
        vision_pyramid=pyramid,
        default_image_path=png_path,
    ) as engine:
        with pytest.raises(KillSwitchError):
            engine._handle_tier3(
                "Submit button",
                "http://localhost",
                "/",
                "vp0",
                {"image_path": str(png_path)},
            )
    assert called is False


def test_unconfigured_jev_key_abstains_honestly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for env_var in ("JEV_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(env_var, raising=False)
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)

    png_path = _make_minimal_png(tmp_path / "unconfigured.png")
    with VisualQaEngine(
        db_path=tmp_path / "cul.db",
        default_image_path=png_path,
    ) as engine:
        result = engine._handle_tier3(
            "Primary CTA button",
            "http://localhost",
            "/",
            "vp1",
            {"image_path": str(png_path)},
        )

    assert result["tier"] == 3
    assert result["abstained"] is True
    assert result["cache_written"] is False
    assert result.get("live_verified") is not True


def test_tier3_match_writes_back_to_tier0_element_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_CUL_KILL_SWITCH", raising=False)
    png_path = _make_minimal_png(tmp_path / "matched.png", width=64, height=64)

    def _fake_ask_pack(
        state: Any = None, questions: list[dict[str, Any]] | None = None, **_kwargs: Any
    ) -> dict[str, Any]:
        answers = {}
        for q in questions or []:
            qid = q["id"]
            qtype = q.get("type")
            if qtype == "box" or "box" in str(qid):
                answers[qid] = {
                    "top": 0.1,
                    "bottom": 0.5,
                    "left": 0.2,
                    "right": 0.6,
                    "confidence": 0.94,
                }
            else:
                answers[qid] = {"noul": 0.94}
        return {"answers": answers, "model": "synthetic-jev-test"}

    pyramid = JevVisualPyramid(ask_pack_fn=_fake_ask_pack)
    with VisualQaEngine(
        db_path=tmp_path / "cul.db",
        vision_pyramid=pyramid,
        default_image_path=png_path,
    ) as engine:
        result = engine._handle_tier3(
            "Submit button",
            "http://localhost",
            "/checkout",
            "vp2",
            {"image_path": str(png_path), "element_key": "submit-btn"},
        )
        hits = engine.element_store.search(
            "Submit button",
            app_origin="http://localhost",
            route_pattern="/checkout",
            viewport_hash="vp2",
            limit=5,
        )

    assert result["tier"] == 3
    assert result["abstained"] is False
    assert result["cache_written"] is True
    assert result["answered_model"] == "synthetic-jev-test"
    assert len(hits) >= 1
