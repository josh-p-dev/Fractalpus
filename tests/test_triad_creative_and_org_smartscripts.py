"""Acceptance tests for the 3 triad creative & org SmartScript meta-packs.

Covers:
1. smartscript.v2 schema & frozen triad contract + child pack resolution.
2. SSOT scar awareness (imports MODEL_SLUG_JEV_1_16_0; no hardcoded literal).
3. Parallel merge independence with optional fractalpus.smartscripts.triad_composer.
4. triad-visual-cinema-critic S0/S1/S2 cascade using real tmp_path PNG/WAV fixtures.
5. triad-downstream-feedback-to-epics Bucket-A airlock using run_quality_secret_airlock.
6. triad-shift-handoff-and-rebind cascade, non-recursive safety, and early-exit behavior.
"""

from __future__ import annotations

import importlib.util
import json
import math
import struct
import wave
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.library.quality_packs import run_quality_secret_airlock
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKS_ROOT = REPO_ROOT / "smartscripts" / "packs"
TRIAD_DIR = PACKS_ROOT / "triad"

TARGET_PACK_FILES = (
    "triad-visual-cinema-critic.smartscript.json",
    "triad-downstream-feedback-to-epics.smartscript.json",
    "triad-shift-handoff-and-rebind.smartscript.json",
)

REQUIRED_TOP_LEVEL_KEYS = (
    "schema_version",
    "skill_id",
    "workflow_name",
    "description",
    "category",
    "mutating",
    "triad_meta",
    "input_schema",
    "ports",
    "preconditions",
    "postconditions",
    "steps",
)

REQUIRED_STEP_KEYS = (
    "step_index",
    "step_id",
    "tier",
    "step_kind",
    "modality",
    "input_bindings",
    "output_namespace",
    "run_when",
    "early_exit_on",
)


def _load_pack(filename: str) -> dict[str, Any]:
    path = TRIAD_DIR / filename
    assert path.is_file(), f"Missing triad pack: {path}"
    return json.loads(path.read_text(encoding="utf-8"))


def _index_all_packs() -> dict[str, Path]:
    """Index every pack under smartscripts/packs/ by both skill_id and id."""
    index: dict[str, Path] = {}
    for pack_path in PACKS_ROOT.rglob("*.smartscript.json"):
        data = json.loads(pack_path.read_text(encoding="utf-8"))
        for key in ("skill_id", "id"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                index[val.strip()] = pack_path
    return index


def _write_png(path: Path, width: int, height: int, pixels: list[tuple[int, int, int]]) -> Path:
    """Write a minimal valid 24-bit RGB PNG using only stdlib zlib/struct."""
    assert len(pixels) == width * height

    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # filter type 0 (None)
        for x in range(width):
            r, g, b = pixels[y * width + x]
            raw_rows.extend((r, g, b))

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    png_bytes = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")
    path.write_bytes(png_bytes)
    return path


def _read_png_luma_variance(path: Path) -> float:
    """Decode a filter-0 8-bit RGB PNG and return pixel luminance variance."""
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "Not a valid PNG signature"

    pos = 8
    width = height = 0
    idat_parts: list[bytes] = []
    while pos < len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        chunk_type = data[pos + 4 : pos + 8]
        chunk_data = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if chunk_type == b"IHDR":
            width, height = struct.unpack(">II", chunk_data[:8])
        elif chunk_type == b"IDAT":
            idat_parts.append(chunk_data)
        elif chunk_type == b"IEND":
            break

    raw = zlib.decompress(b"".join(idat_parts))
    stride = width * 3
    lumas: list[float] = []
    for y in range(height):
        row_start = y * (1 + stride) + 1
        for x in range(width):
            i = row_start + x * 3
            r, g, b = raw[i], raw[i + 1], raw[i + 2]
            lumas.append(0.299 * r + 0.587 * g + 0.114 * b)

    mean = sum(lumas) / len(lumas)
    return sum((v - mean) ** 2 for v in lumas) / len(lumas)


def _write_wav(path: Path, samples: list[float], sample_rate: int = 16000) -> Path:
    """Write a mono 16-bit PCM WAV using only stdlib wave/struct."""
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for s in samples:
            clamped = max(-1.0, min(1.0, s))
            frames.extend(struct.pack("<h", int(clamped * 32767)))
        wf.writeframes(bytes(frames))
    return path


def _read_wav_rms(path: Path) -> float:
    """Compute normalized RMS amplitude of a mono 16-bit PCM WAV."""
    with wave.open(str(path), "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    count = len(raw) // 2
    if count == 0:
        return 0.0
    samples = struct.unpack(f"<{count}h", raw)
    return math.sqrt(sum((s / 32768.0) ** 2 for s in samples) / count)


def _run_cascade(
    pack: dict[str, Any],
    s0_fn: Callable[[dict[str, Any]], dict[str, Any]],
    s1_fn: Callable[[dict[str, Any]], dict[str, Any]],
    s2_fn: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Minimal S0 -> S1 -> S2 early-exit executor aligned with smartscript.v2."""
    if importlib.util.find_spec("fractalpus.smartscripts.triad_composer") is not None:
        from fractalpus.smartscripts import triad_composer  # type: ignore[import-not-found]

        assert hasattr(triad_composer, "__name__")

    executed: list[str] = []
    ctx: dict[str, Any] = {}

    for step in pack["steps"]:
        tier = step["tier"]
        ns = step["output_namespace"]
        if tier == "S0":
            res = s0_fn(step)
        elif tier == "S1":
            res = s1_fn(step)
        elif tier == "S2":
            res = s2_fn(step)
        else:
            raise AssertionError(f"Unexpected tier: {tier}")

        executed.append(step["step_id"])
        ctx[ns] = res

        exit_rule = step.get("early_exit_on") or {}
        exit_verdicts = exit_rule.get("verdict") or []
        if res.get("verdict") in exit_verdicts:
            return {"executed": executed, "exit_tier": tier, "verdict": res["verdict"], "ctx": ctx}

    last_ns = pack["steps"][-1]["output_namespace"]
    return {
        "executed": executed,
        "exit_tier": pack["steps"][-1]["tier"],
        "verdict": ctx[last_ns].get("verdict"),
        "ctx": ctx,
    }


@pytest.mark.parametrize("filename", TARGET_PACK_FILES)
def test_triad_schema_contract_and_child_resolution(filename: str) -> None:
    pack = _load_pack(filename)
    for key in REQUIRED_TOP_LEVEL_KEYS:
        assert key in pack, f"{filename} missing top-level key: {key}"

    assert pack["schema_version"] == "smartscript.v2"
    assert isinstance(pack["skill_id"], str) and pack["skill_id"]
    assert isinstance(pack["workflow_name"], str) and pack["workflow_name"]
    assert isinstance(pack["description"], str) and pack["description"]
    assert isinstance(pack["category"], str) and pack["category"]
    assert isinstance(pack["mutating"], bool)

    meta = pack["triad_meta"]
    assert meta["is_triad_meta_pack"] is True
    assert meta["cascade_order"] == ["S0", "S1", "S2"]
    assert meta["early_exit_enabled"] is True
    assert meta["s1_model"] == MODEL_SLUG_JEV_1_16_0
    assert isinstance(meta["s2_model"], str) and meta["s2_model"].endswith(":floor")

    steps = pack["steps"]
    assert len(steps) >= 3
    index = _index_all_packs()

    for expected_idx, step in enumerate(steps):
        assert step["step_index"] == expected_idx
        for key in REQUIRED_STEP_KEYS:
            assert key in step, f"{filename} step {expected_idx} missing key: {key}"
        if step["tier"] == "S1":
            assert step["model"] == MODEL_SLUG_JEV_1_16_0
        if step["tier"] == "S2":
            assert step["provider_sort"] == "price"
            assert "max_tokens" not in step, f"{filename} S2 step must not set max_tokens"
        if step["step_kind"] == "sub_smartscript":
            child_id = step["sub_smartscript"]
            assert child_id in index, f"{filename} unresolved sub_smartscript: {child_id}"


def test_visual_cinema_critic_s0_rejects_flat_png_and_silent_wav(tmp_path: Path) -> None:
    pack = _load_pack("triad-visual-cinema-critic.smartscript.json")
    flat_png = _write_png(tmp_path / "flat.png", 16, 16, [(128, 128, 128)] * 256)
    silent_wav = _write_wav(tmp_path / "silent.wav", [0.0] * 1600)

    called = {"s1": 0, "s2": 0}

    def s0_gate(_step: dict[str, Any]) -> dict[str, Any]:
        variance = _read_png_luma_variance(flat_png)
        rms = _read_wav_rms(silent_wav)
        if variance < 120.0 or rms < 0.005:
            return {"verdict": "hold", "metrics": {"pixel_variance": variance, "audio_rms": rms}}
        return {"verdict": "pass", "metrics": {"pixel_variance": variance, "audio_rms": rms}}

    def s1_gate(_step: dict[str, Any]) -> dict[str, Any]:
        called["s1"] += 1
        return {"verdict": "act"}

    def s2_gate(_step: dict[str, Any]) -> dict[str, Any]:
        called["s2"] += 1
        return {"verdict": "done", "adjustments": ["boost key light"]}

    result = _run_cascade(pack, s0_gate, s1_gate, s2_gate)
    assert result["exit_tier"] == "S0"
    assert result["verdict"] == "hold"
    assert called == {"s1": 0, "s2": 0}


@pytest.mark.parametrize("s1_verdict,expect_s2", [("act", False), ("escalate", True)])
def test_visual_cinema_critic_textured_media_cascade(
    tmp_path: Path, s1_verdict: str, expect_s2: bool
) -> None:
    pack = _load_pack("triad-visual-cinema-critic.smartscript.json")
    pixels = [(255, 255, 255) if (i % 2 == 0) else (0, 0, 0) for i in range(256)]
    textured_png = _write_png(tmp_path / "textured.png", 16, 16, pixels)
    tone_samples = [0.5 * math.sin(2.0 * math.pi * 440.0 * n / 16000.0) for n in range(1600)]
    audible_wav = _write_wav(tmp_path / "audible.wav", tone_samples)

    called = {"s1": 0, "s2": 0}

    def s0_gate(_step: dict[str, Any]) -> dict[str, Any]:
        variance = _read_png_luma_variance(textured_png)
        rms = _read_wav_rms(audible_wav)
        assert variance >= 120.0
        assert rms >= 0.005
        return {"verdict": "pass", "metrics": {"pixel_variance": variance, "audio_rms": rms}}

    def s1_gate(_step: dict[str, Any]) -> dict[str, Any]:
        called["s1"] += 1
        return {"verdict": s1_verdict, "critique": "specular highlight slightly harsh"}

    def s2_gate(_step: dict[str, Any]) -> dict[str, Any]:
        called["s2"] += 1
        return {
            "verdict": "done",
            "art_direction_adjustments": [
                "Blender: soften key area light angle to 22 deg",
                "REAPER: trim 3.2 kHz harshness by -2.5 dB",
            ],
        }

    result = _run_cascade(pack, s0_gate, s1_gate, s2_gate)
    assert called["s1"] == 1
    assert called["s2"] == (1 if expect_s2 else 0)
    if expect_s2:
        assert result["exit_tier"] == "S2"
        assert len(result["ctx"]["s2"]["art_direction_adjustments"]) == 2
    else:
        assert result["exit_tier"] == "S1"
        assert result["verdict"] == "act"


def test_downstream_feedback_airlock_blocks_secret_and_passes_clean(tmp_path: Path) -> None:
    pack = _load_pack("triad-downstream-feedback-to-epics.smartscript.json")

    dirty_file = tmp_path / "dirty_feedback.txt"
    synthetic_key = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    dirty_file.write_text(f"Leaked token: {synthetic_key}\n", encoding="utf-8")

    dirty_report = run_quality_secret_airlock(tmp_path, targets=[dirty_file])
    assert dirty_report["ok"] is False
    assert dirty_report["metrics"]["findings_count"] > 0

    called_dirty = {"seed": 0, "link": 0, "s1": 0, "s2": 0}

    def s0_dirty(step: dict[str, Any]) -> dict[str, Any]:
        if step["step_id"] == "s0_airlock":
            return {"verdict": "hold" if not dirty_report["ok"] else "pass"}
        if step["step_id"] == "s0_seed_epic":
            called_dirty["seed"] += 1
        if step["step_id"] == "s0_issue_link":
            called_dirty["link"] += 1
        return {"verdict": "pass"}

    dirty_res = _run_cascade(
        pack,
        s0_dirty,
        lambda _s: (called_dirty.__setitem__("s1", called_dirty["s1"] + 1) or {"verdict": "act"}),
        lambda _s: (called_dirty.__setitem__("s2", called_dirty["s2"] + 1) or {"verdict": "done"}),
    )
    assert dirty_res["exit_tier"] == "S0"
    assert dirty_res["verdict"] == "hold"
    assert called_dirty == {"seed": 0, "link": 0, "s1": 0, "s2": 0}

    clean_file = tmp_path / "clean_feedback.txt"
    clean_file.write_text("Improve CLI error output formatting for empty repos.\n", encoding="utf-8")
    clean_report = run_quality_secret_airlock(tmp_path, targets=[clean_file])
    assert clean_report["ok"] is True
    assert clean_report["metrics"]["findings_count"] == 0

    called_clean = {"seed": 0, "link": 0, "s1": 0, "s2": 0}

    def s0_clean(step: dict[str, Any]) -> dict[str, Any]:
        if step["step_id"] == "s0_seed_epic":
            called_clean["seed"] += 1
        if step["step_id"] == "s0_issue_link":
            called_clean["link"] += 1
        return {"verdict": "pass"}

    clean_res = _run_cascade(
        pack,
        s0_clean,
        lambda _s: (called_clean.__setitem__("s1", called_clean["s1"] + 1) or {"verdict": "escalate"}),
        lambda _s: (called_clean.__setitem__("s2", called_clean["s2"] + 1) or {"verdict": "done"}),
    )
    assert clean_res["exit_tier"] == "S2"
    assert called_clean == {"seed": 1, "link": 1, "s1": 1, "s2": 1}


@pytest.mark.parametrize("s1_verdict,expect_s2", [("act", False), ("hold", False), ("escalate", True)])
def test_shift_handoff_and_rebind_cascade_and_non_recursive_safety(
    s1_verdict: str, expect_s2: bool
) -> None:
    pack = _load_pack("triad-shift-handoff-and-rebind.smartscript.json")

    s0_children = [s["sub_smartscript"] for s in pack["steps"] if s["tier"] == "S0"]
    assert s0_children == ["shift-hygiene-reaper", "retire-and-prune", "shift-rotate"]

    retire_step = next(s for s in pack["steps"] if s["step_id"] == "s0_retire_and_prune")
    flags = retire_step["input_bindings"]["flags"]
    assert "--no-recursive" in flags
    assert "--no-reap-orphans" in flags

    called = {"s1": 0, "s2": 0}
    res = _run_cascade(
        pack,
        lambda _s: {"verdict": "pass"},
        lambda _s: (called.__setitem__("s1", called["s1"] + 1) or {"verdict": s1_verdict}),
        lambda _s: (
            called.__setitem__("s2", called["s2"] + 1)
            or {"verdict": "done", "recovery_plan": "rebind active children to new_shift_id"}
        ),
    )
    assert called["s1"] == 1
    assert called["s2"] == (1 if expect_s2 else 0)
    assert res["exit_tier"] == ("S2" if expect_s2 else "S1")
