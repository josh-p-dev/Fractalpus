"""Offline deterministic tests for JEV vision auto-downscale/letterboxing and batch chunking.

Covers automatic image resizing/letterboxing, raw-file digest preservation,
proactive vision token-budget batch planning, reactive HTTP 400
``max_tokens_exceeded`` bisection, and single-question termination.
Uses real Pillow-encoded images and mock ``opener`` transport — zero network,
zero real API keys.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock
from urllib import error as urllib_error

import pytest

Image = pytest.importorskip("PIL.Image")

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import jev_adapter  # noqa: E402
import jev_receipts  # noqa: E402


class _FakeHTTPResponse:
    """Minimal context-manager mock for urllib.request.urlopen responses."""

    def __init__(self, body: bytes | str, status: int = 200, headers: dict[str, str] | None = None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self._fp = io.BytesIO(body)
        self.status = status
        self.headers = headers or {}

    def read(self, amt: int = -1) -> bytes:
        return self._fp.read(amt)

    def getcode(self) -> int:
        return self.status

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._fp.close()


def _make_http_error(
    code: int,
    body: str = "{}",
    headers: dict[str, str] | None = None,
) -> urllib_error.HTTPError:
    return urllib_error.HTTPError(
        url="https://api.example.invalid/v1/systemone",
        code=code,
        msg=f"HTTP {code}",
        hdrs=headers or {},
        fp=io.BytesIO(body.encode("utf-8")),
    )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_png(
    width: int,
    height: int,
    *,
    mode: str = "RGB",
    color: tuple[int, ...] = (20, 110, 200),
) -> bytes:
    img = Image.new(mode, (width, height), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg(
    width: int,
    height: int,
    *,
    color: tuple[int, int, int] = (30, 140, 60),
) -> bytes:
    img = Image.new("RGB", (width, height), color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _make_questions(count: int, *, q_type: str = "noul") -> list[dict[str, Any]]:
    questions: list[dict[str, Any]] = []
    for i in range(count):
        qid = f"q{i + 1}"
        if q_type == "choice":
            questions.append(
                {
                    "id": qid,
                    "type": "choice",
                    "prompt": f"Choose option for {qid}",
                    "criteria": {"a": "Option A", "b": "Option B"},
                }
            )
        elif q_type == "box":
            questions.append(
                {
                    "id": qid,
                    "type": "box",
                    "prompt": f"Locate target for {qid}",
                }
            )
        else:
            questions.append(
                {
                    "id": qid,
                    "type": "noul",
                    "prompt": f"Is condition {qid} satisfied?",
                }
            )
    return questions


def _build_mock_answers_dict(qmap: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for idx, (qid, qbody) in enumerate(qmap.items()):
        qtype = qbody.get("type", "noul")
        if qtype == "choice":
            out[qid] = {"probabilities": {"a": 0.8, "b": 0.2}, "choice": "a"}
        elif qtype == "box":
            out[qid] = {
                "top": 0.1,
                "bottom": 0.5,
                "left": 0.1,
                "right": 0.5,
                "confidence": 0.9,
            }
        else:
            out[qid] = {"noul": round(0.5 + ((idx % 4) * 0.1), 2)}
    return out


def _build_mock_answers_list(qmap: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx, (qid, qbody) in enumerate(qmap.items()):
        qtype = qbody.get("type", "noul")
        if qtype == "choice":
            out.append(
                {
                    "id": qid,
                    "type": "choice",
                    "probabilities": {"a": 0.75, "b": 0.25},
                    "choice": "a",
                }
            )
        else:
            out.append(
                {
                    "id": qid,
                    "type": "noul",
                    "probability": round(0.6 + ((idx % 3) * 0.1), 2),
                }
            )
    return out


def _load_receipts(ledger_path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


class _IsolatedVisionTestCase(unittest.TestCase):
    """Base test case isolating env keys, winreg, local config, and receipt ledger."""

    def setUp(self) -> None:
        super().setUp()
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp_dir.cleanup)
        self.tmp_path = Path(self._tmp_dir.name)
        self.ledger_path = self.tmp_path / "jev_receipts.jsonl"

        winreg_patcher = mock.patch.object(jev_adapter, "_read_winreg_key", return_value=None)
        winreg_patcher.start()
        self.addCleanup(winreg_patcher.stop)

        cfg_patcher = mock.patch.object(
            jev_adapter,
            "LOCAL_CONFIG_PATH",
            self.tmp_path / ".ops" / "fractalpus.local.json",
        )
        cfg_patcher.start()
        self.addCleanup(cfg_patcher.stop)

        env_patcher = mock.patch.dict(os.environ, {"JEV_API_KEY": "test-fake-key"}, clear=True)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def _decode_wire_image(self, req_body: dict[str, Any], asset_id: str) -> bytes:
        spec = req_body["assets"][asset_id]
        self.assertEqual(spec["type"], "image")
        return base64.b64decode(spec["data_base64"].encode("ascii"), validate=True)

    def _assert_rgb_png_dims(self, png_bytes: bytes, expected_w: int, expected_h: int) -> Image.Image:
        img = Image.open(io.BytesIO(png_bytes))
        self.assertEqual(img.format, "PNG")
        self.assertEqual(img.mode, "RGB")
        self.assertEqual(img.size, (expected_w, expected_h))
        return img


class TestPrepareVisionImageBytesUnit(unittest.TestCase):
    """Unit tests for prepare_vision_image_bytes."""

    def test_defaults_constants(self) -> None:
        self.assertEqual(jev_adapter.DEFAULT_VISION_MAX_DIM, 1024)
        self.assertEqual(jev_adapter.DEFAULT_VISION_MIN_DIM, 512)
        self.assertEqual(jev_adapter.DEFAULT_VISION_MAX_QUESTIONS_PER_BATCH, 4)
        self.assertEqual(jev_adapter.DEFAULT_VISION_MAX_INPUT_TOKENS, 4800)

    def test_rgba_transparent_oversized_composites_onto_white(self) -> None:
        # Fully transparent red RGBA image oversized to trigger downscale + RGBA->RGB composite.
        raw_rgba = _make_png(1280, 720, mode="RGBA", color=(255, 0, 0, 0))
        prep = jev_adapter.prepare_vision_image_bytes(raw_rgba)

        self.assertTrue(prep["resized"])
        self.assertEqual(prep["format"], "png")
        self.assertEqual(prep["original_dimensions"], [1280, 720])
        self.assertEqual(prep["sent_dimensions"], [1024, 576])
        self.assertEqual(prep["transcoded_sha256"], _sha256_bytes(prep["wire_bytes"]))

        out_img = Image.open(io.BytesIO(prep["wire_bytes"]))
        self.assertEqual(out_img.format, "PNG")
        self.assertEqual(out_img.mode, "RGB")
        self.assertEqual(out_img.size, (1024, 576))
        # Fully transparent pixels composited onto white background must be (255, 255, 255).
        self.assertEqual(out_img.getpixel((512, 288)), (255, 255, 255))

    def test_rgba_semi_transparent_blends_with_white(self) -> None:
        # 50% opaque pure red over white should blend to ~(255, 128, 128).
        raw_rgba = _make_png(1280, 720, mode="RGBA", color=(255, 0, 0, 128))
        prep = jev_adapter.prepare_vision_image_bytes(raw_rgba)
        self.assertTrue(prep["resized"])
        out_img = Image.open(io.BytesIO(prep["wire_bytes"]))
        self.assertEqual(out_img.mode, "RGB")
        r, g, b = out_img.getpixel((100, 100))
        self.assertGreaterEqual(r, 250)
        self.assertTrue(120 <= g <= 135, f"unexpected green channel {g}")
        self.assertTrue(120 <= b <= 135, f"unexpected blue channel {b}")

    def test_oversized_jpeg_transcodes_to_png(self) -> None:
        raw_jpg = _make_jpeg(2560, 1440)
        prep = jev_adapter.prepare_vision_image_bytes(raw_jpg)

        self.assertTrue(prep["resized"])
        self.assertEqual(prep["format"], "png")
        self.assertEqual(prep["original_dimensions"], [2560, 1440])
        self.assertEqual(prep["sent_dimensions"], [1024, 576])
        self.assertEqual(prep["transcoded_sha256"], _sha256_bytes(prep["wire_bytes"]))
        out_img = Image.open(io.BytesIO(prep["wire_bytes"]))
        self.assertEqual(out_img.format, "PNG")
        self.assertEqual(out_img.mode, "RGB")
        self.assertEqual(out_img.size, (1024, 576))

    def test_in_bounds_passthrough_exact_bytes(self) -> None:
        for w, h in ((512, 512), (1024, 576), (800, 600)):
            with self.subTest(dims=(w, h)):
                raw = _make_png(w, h)
                prep = jev_adapter.prepare_vision_image_bytes(raw)
                self.assertFalse(prep["resized"])
                self.assertEqual(prep["format"], "png")
                self.assertEqual(prep["wire_bytes"], raw)
                self.assertEqual(prep["original_dimensions"], [w, h])
                self.assertEqual(prep["sent_dimensions"], [w, h])
                self.assertIsNone(prep["transcoded_sha256"])

    def test_synthetic_non_decodable_png_header_graceful_fallback(self) -> None:
        # Valid PNG magic + IHDR declaring 1920x1080, but truncated (not decodable by Pillow).
        import struct

        ihdr_data = struct.pack(">IIBBBBB", 1920, 1080, 8, 2, 0, 0, 0)
        fake_png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4s", 13, b"IHDR") + ihdr_data + b"\x00\x00\x00\x00"
        prep = jev_adapter.prepare_vision_image_bytes(fake_png)
        self.assertFalse(prep["resized"])
        self.assertEqual(prep["wire_bytes"], fake_png)
        self.assertEqual(prep["original_dimensions"], [1920, 1080])
        self.assertEqual(prep["sent_dimensions"], [1920, 1080])
        self.assertIsNone(prep["transcoded_sha256"])

    def test_letterbox_wide_and_tall_geometry(self) -> None:
        wide_raw = _make_png(1941, 720, color=(10, 20, 30))
        wide_prep = jev_adapter.prepare_vision_image_bytes(wide_raw)
        self.assertTrue(wide_prep["resized"])
        self.assertEqual(wide_prep["sent_dimensions"], [1024, 512])
        wide_img = Image.open(io.BytesIO(wide_prep["wire_bytes"]))
        # Top-left content region retains original color; bottom letterbox padding (y >= 380) is white.
        self.assertEqual(wide_img.getpixel((10, 10)), (10, 20, 30))
        self.assertEqual(wide_img.getpixel((10, 450)), (255, 255, 255))

        tall_raw = _make_png(800, 4000, color=(40, 50, 60))
        tall_prep = jev_adapter.prepare_vision_image_bytes(tall_raw)
        self.assertTrue(tall_prep["resized"])
        self.assertEqual(tall_prep["sent_dimensions"], [512, 1024])
        tall_img = Image.open(io.BytesIO(tall_prep["wire_bytes"]))
        # Top-left content region retains original color; right letterbox padding (x >= 205) is white.
        self.assertEqual(tall_img.getpixel((10, 10)), (40, 50, 60))
        self.assertEqual(tall_img.getpixel((400, 10)), (255, 255, 255))


class TestTokenEstimatorAndBatchPlannerUnit(unittest.TestCase):
    """Unit tests for estimate_vision_request_tokens and plan_vision_question_batches."""

    def test_estimate_vision_request_tokens_formula_and_sent_dimensions_priority(self) -> None:
        state = {"task": "inspect"}
        qmap = {
            "q_noul": {"type": "noul", "prompt": "ok?"},
            "q_box": {"type": "box", "prompt": "where?"},
            "q_choice": {"type": "choice", "prompt": "which?", "criteria": ["a", "b"]},
            "q_score": {"type": "score", "prompt": "rate"},
        }
        digests = [
            # sent_dimensions MUST be preferred over width_px / height_px
            {"width_px": 2560, "height_px": 1440, "sent_dimensions": [1024, 576]},
            # fallback to width_px / height_px when sent_dimensions is absent
            {"width_px": 512, "height_px": 512},
        ]
        got = jev_adapter.estimate_vision_request_tokens(state, qmap, digests)

        expected_img = math.ceil((1024 * 576) / 160.0) + math.ceil((512 * 512) / 160.0)
        compact = json.dumps(
            {"state": state, "questions": qmap},
            separators=(",", ":"),
            ensure_ascii=False,
        )
        expected_text = math.ceil(len(compact) / 3.0)
        expected_overhead = 180 + 240 + 240 + 180
        self.assertEqual(got, expected_img + expected_text + expected_overhead)

    def test_estimate_vision_request_tokens_no_images(self) -> None:
        state = {"k": "v"}
        qmap = {"q1": {"type": "noul", "prompt": "yes?"}}
        got = jev_adapter.estimate_vision_request_tokens(state, qmap, ())
        compact = json.dumps(
            {"state": state, "questions": qmap},
            separators=(",", ":"),
            ensure_ascii=False,
        )
        self.assertEqual(got, math.ceil(len(compact) / 3.0) + 180)

    def test_plan_batches_single_question_passthrough(self) -> None:
        qmap = {"only": {"type": "noul", "prompt": "single?"}}
        batches = jev_adapter.plan_vision_question_batches({"a": 1}, qmap, ())
        self.assertEqual(len(batches), 1)
        self.assertEqual(list(batches[0].keys()), ["only"])

    def test_plan_batches_respects_max_questions_and_preserves_order(self) -> None:
        qmap = {f"q{i}": {"type": "noul", "prompt": f"p{i}"} for i in range(1, 10)}
        batches = jev_adapter.plan_vision_question_batches(
            {"task": "check"},
            qmap,
            [{"sent_dimensions": [512, 512]}],
            max_questions_per_batch=4,
            max_input_tokens=100_000,
        )
        self.assertEqual([len(b) for b in batches], [4, 4, 1])
        flattened = [qid for b in batches for qid in b.keys()]
        self.assertEqual(flattened, [f"q{i}" for i in range(1, 10)])

    def test_plan_batches_splits_early_on_token_budget(self) -> None:
        # Large question prompts force splits before hitting max_questions_per_batch=4.
        qmap = {f"q{i}": {"type": "noul", "prompt": "x" * 900} for i in range(1, 7)}
        batches = jev_adapter.plan_vision_question_batches(
            {"task": "check"},
            qmap,
            [{"sent_dimensions": [1024, 576]}],
            max_questions_per_batch=4,
            max_input_tokens=4800,
        )
        self.assertGreater(len(batches), 2)
        for batch in batches:
            self.assertGreaterEqual(len(batch), 1)
            self.assertLessEqual(len(batch), 4)
        self.assertEqual([qid for b in batches for qid in b.keys()], [f"q{i}" for i in range(1, 7)])

    def test_plan_batches_always_allows_at_least_one_question(self) -> None:
        # Even if a single question exceeds max_input_tokens, it still forms its own 1q batch.
        qmap = {"q1": {"type": "noul", "prompt": "a" * 300}, "q2": {"type": "noul", "prompt": "b" * 300}}
        batches = jev_adapter.plan_vision_question_batches(
            {"big": "s" * 500},
            qmap,
            [{"sent_dimensions": [1024, 1024]}],
            max_questions_per_batch=4,
            max_input_tokens=100,
        )
        self.assertEqual([list(b.keys()) for b in batches], [["q1"], ["q2"]])


class TestVisionImageResizeIntegration(_IsolatedVisionTestCase):
    """Integration tests covering scenarios 1-5 via ask_pack."""

    def _run_vision_call(self, assets: dict[str, Any]) -> tuple[jev_adapter.JevDecision, list[dict[str, Any]]]:
        captured: list[dict[str, Any]] = []

        def fake_opener(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            captured.append(body)
            return _FakeHTTPResponse(
                json.dumps(
                    {
                        "model": "jev-1.16.0",
                        "usage": {"input_tokens": 120, "output_tokens": 15},
                        "answers": _build_mock_answers_dict(body["questions"]),
                    }
                )
            )

        decision = jev_adapter.ask_pack(
            {"task": "vision_check"},
            _make_questions(1),
            assets=assets,
            enable_images=True,
            opener=fake_opener,
            receipt_ledger_path=self.ledger_path,
        )
        return decision, captured

    # Scenario 1: Oversized 1941x720 PNG -> 1024x512 RGB PNG
    def test_scenario_1_oversized_1941x720_letterboxed_to_1024x512(self) -> None:
        raw_png = _make_png(1941, 720, color=(15, 80, 190))
        raw_sha = _sha256_bytes(raw_png)

        decision, captured = self._run_vision_call({"wide_shot": raw_png})
        self.assertEqual(decision.status, "ok")
        self.assertEqual(len(captured), 1)

        sent_bytes = self._decode_wire_image(captured[0], "wide_shot")
        sent_img = self._assert_rgb_png_dims(sent_bytes, 1024, 512)
        sent_w, sent_h = sent_img.size
        self.assertTrue(512 <= sent_w <= 1024 and 512 <= sent_h <= 1024)
        self.assertLessEqual(max(sent_w / sent_h, sent_h / sent_w), 2.0)

        self.assertEqual(len(decision.image_digests), 1)
        d = decision.image_digests[0]
        self.assertEqual(d["sha256"], raw_sha)
        self.assertEqual(d["width_px"], 1941)
        self.assertEqual(d["height_px"], 720)
        self.assertEqual(d["bytes"], len(raw_png))
        self.assertEqual(d["original_dimensions"], [1941, 720])
        self.assertEqual(d["sent_dimensions"], [1024, 512])
        self.assertEqual(d["transcoded_sha256"], _sha256_bytes(sent_bytes))
        self.assertNotEqual(d["transcoded_sha256"], raw_sha)
        # Bottom letterbox region is white.
        self.assertEqual(sent_img.getpixel((50, 480)), (255, 255, 255))

    # Scenario 2: Oversized 1280x720 and 2560x1440 -> exact 1024x576 (NOT 768x432)
    def test_scenario_2_oversized_16x9_to_exact_1024x576(self) -> None:
        for orig_w, orig_h in ((1280, 720), (2560, 1440)):
            with self.subTest(dims=(orig_w, orig_h)):
                raw_png = _make_png(orig_w, orig_h, color=(90, 40, 160))
                raw_sha = _sha256_bytes(raw_png)

                decision, captured = self._run_vision_call({"frame": raw_png})
                self.assertEqual(decision.status, "ok")
                self.assertEqual(len(captured), 1)

                sent_bytes = self._decode_wire_image(captured[0], "frame")
                self._assert_rgb_png_dims(sent_bytes, 1024, 576)

                d = decision.image_digests[0]
                self.assertEqual(d["sha256"], raw_sha)
                self.assertEqual(d["width_px"], orig_w)
                self.assertEqual(d["height_px"], orig_h)
                self.assertEqual(d["bytes"], len(raw_png))
                self.assertEqual(d["original_dimensions"], [orig_w, orig_h])
                self.assertEqual(d["sent_dimensions"], [1024, 576])
                self.assertNotEqual(d["sent_dimensions"], [768, 432])
                self.assertEqual(d["transcoded_sha256"], _sha256_bytes(sent_bytes))

    # Scenario 3: Tall 800x4000 PNG -> 512x1024 RGB PNG
    def test_scenario_3_tall_800x4000_letterboxed_to_512x1024(self) -> None:
        raw_png = _make_png(800, 4000, color=(200, 100, 30))
        raw_sha = _sha256_bytes(raw_png)

        decision, captured = self._run_vision_call({"scroll_page": raw_png})
        self.assertEqual(decision.status, "ok")
        self.assertEqual(len(captured), 1)

        sent_bytes = self._decode_wire_image(captured[0], "scroll_page")
        sent_img = self._assert_rgb_png_dims(sent_bytes, 512, 1024)
        self.assertTrue(512 <= sent_img.size[0] <= 1024 and 512 <= sent_img.size[1] <= 1024)
        self.assertLessEqual(sent_img.size[1] / sent_img.size[0], 2.0)

        d = decision.image_digests[0]
        self.assertEqual(d["sha256"], raw_sha)
        self.assertEqual(d["width_px"], 800)
        self.assertEqual(d["height_px"], 4000)
        self.assertEqual(d["bytes"], len(raw_png))
        self.assertEqual(d["original_dimensions"], [800, 4000])
        self.assertEqual(d["sent_dimensions"], [512, 1024])
        self.assertEqual(d["transcoded_sha256"], _sha256_bytes(sent_bytes))
        # Right letterbox region is white.
        self.assertEqual(sent_img.getpixel((450, 50)), (255, 255, 255))

    # Scenario 4: Both raw bytes AND pre-encoded mapping assets get auto-resized
    def test_scenario_4_raw_bytes_and_mapping_assets_auto_resized(self) -> None:
        raw_wide = _make_png(1941, 720, color=(12, 34, 56))
        raw_hd = _make_png(1280, 720, color=(78, 90, 12))
        assets = {
            "raw_img": raw_wide,
            "b64_img": {
                "type": "image",
                "format": "png",
                "data_base64": base64.b64encode(raw_hd).decode("ascii"),
            },
        }

        decision, captured = self._run_vision_call(assets)
        self.assertEqual(decision.status, "ok")
        self.assertEqual(len(captured), 1)

        sent_wide = self._decode_wire_image(captured[0], "raw_img")
        sent_hd = self._decode_wire_image(captured[0], "b64_img")
        self._assert_rgb_png_dims(sent_wide, 1024, 512)
        self._assert_rgb_png_dims(sent_hd, 1024, 576)

        by_label = {d["path_or_label"]: d for d in decision.image_digests}
        self.assertEqual(set(by_label.keys()), {"raw_img", "b64_img"})

        d_raw = by_label["raw_img"]
        self.assertEqual(d_raw["sha256"], _sha256_bytes(raw_wide))
        self.assertEqual(d_raw["width_px"], 1941)
        self.assertEqual(d_raw["height_px"], 720)
        self.assertEqual(d_raw["bytes"], len(raw_wide))
        self.assertEqual(d_raw["original_dimensions"], [1941, 720])
        self.assertEqual(d_raw["sent_dimensions"], [1024, 512])
        self.assertEqual(d_raw["transcoded_sha256"], _sha256_bytes(sent_wide))

        d_b64 = by_label["b64_img"]
        self.assertEqual(d_b64["sha256"], _sha256_bytes(raw_hd))
        self.assertEqual(d_b64["width_px"], 1280)
        self.assertEqual(d_b64["height_px"], 720)
        self.assertEqual(d_b64["bytes"], len(raw_hd))
        self.assertEqual(d_b64["original_dimensions"], [1280, 720])
        self.assertEqual(d_b64["sent_dimensions"], [1024, 576])
        self.assertEqual(d_b64["transcoded_sha256"], _sha256_bytes(sent_hd))

    # Scenario 5: In-bounds 512x512 and 1024x576 pass through byte-for-byte unchanged
    def test_scenario_5_in_bounds_images_passthrough_unchanged(self) -> None:
        for orig_w, orig_h in ((512, 512), (1024, 576)):
            with self.subTest(dims=(orig_w, orig_h)):
                raw_png = _make_png(orig_w, orig_h, color=(33, 66, 99))
                raw_sha = _sha256_bytes(raw_png)

                decision, captured = self._run_vision_call({"exact": raw_png})
                self.assertEqual(decision.status, "ok")
                sent_bytes = self._decode_wire_image(captured[0], "exact")
                self.assertEqual(sent_bytes, raw_png)

                d = decision.image_digests[0]
                self.assertEqual(d["sha256"], raw_sha)
                self.assertEqual(d["width_px"], orig_w)
                self.assertEqual(d["height_px"], orig_h)
                self.assertEqual(d["bytes"], len(raw_png))
                self.assertEqual(d["original_dimensions"], [orig_w, orig_h])
                self.assertEqual(d["sent_dimensions"], [orig_w, orig_h])
                self.assertIsNone(d.get("transcoded_sha256"))


class TestVisionChunkingAndReactiveBisection(_IsolatedVisionTestCase):
    """Integration tests covering scenarios 6-8 via ask_pack."""

    # Scenario 6a: Proactive 6q vision chunking (dict-shaped answers) + receipt chain
    def test_scenario_6_proactive_6q_vision_chunking_dict_answers(self) -> None:
        raw_png = _make_png(1024, 576)
        questions = _make_questions(6, q_type="noul")
        batch_sizes: list[int] = []
        call_idx = 0

        def fake_opener(req, timeout=None):
            nonlocal call_idx
            call_idx += 1
            body = json.loads(req.data.decode("utf-8"))
            batch_sizes.append(len(body["questions"]))
            return _FakeHTTPResponse(
                json.dumps(
                    {
                        "model": "jev-1.16.0",
                        "usage": {"input_tokens": 100 * call_idx, "output_tokens": 10 * call_idx},
                        "answers": _build_mock_answers_dict(body["questions"]),
                    }
                )
            )

        decision = jev_adapter.ask_pack(
            {"task": "vision_6q"},
            questions,
            assets={"screen": raw_png},
            enable_images=True,
            opener=fake_opener,
            receipt_ledger_path=self.ledger_path,
        )

        self.assertEqual(decision.status, "ok")
        self.assertGreaterEqual(len(batch_sizes), 2)
        self.assertTrue(all(1 <= n <= 4 for n in batch_sizes), f"unexpected batch_sizes={batch_sizes}")
        self.assertEqual(sum(batch_sizes), 6)

        merged_answers = decision.answer["answers"]
        self.assertIsInstance(merged_answers, dict)
        self.assertEqual(list(merged_answers.keys()), [q["id"] for q in questions])

        expected_in = sum(100 * i for i in range(1, call_idx + 1))
        expected_out = sum(10 * i for i in range(1, call_idx + 1))
        self.assertEqual(decision.input_tokens, expected_in)
        self.assertEqual(decision.output_tokens, expected_out)
        self.assertEqual(decision.attempts, call_idx)
        self.assertEqual(decision.answer["usage"]["input_tokens"], expected_in)
        self.assertEqual(decision.answer["usage"]["output_tokens"], expected_out)

        self.assertTrue(decision.receipt_emitted)
        chain = jev_receipts.verify_receipt_chain(self.ledger_path)
        self.assertTrue(chain["ok"], chain)
        receipts = _load_receipts(self.ledger_path)
        # Sub-batch receipts + 1 aggregate primary receipt.
        self.assertEqual(len(receipts), call_idx + 1)
        self.assertEqual(receipts[-1]["call_id"], decision.call_id)
        for sub_r in receipts[:-1]:
            self.assertEqual(sub_r["parent_event_id"], decision.call_id)

    # Scenario 6b: Proactive 12q vision chunking (list-shaped answers) + receipt chain
    def test_scenario_6_proactive_12q_vision_chunking_list_answers(self) -> None:
        raw_png = _make_png(512, 512)
        questions = _make_questions(12, q_type="noul")
        batch_sizes: list[int] = []

        def fake_opener(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            batch_sizes.append(len(body["questions"]))
            return _FakeHTTPResponse(
                json.dumps(
                    {
                        "model": "jev-1.16.0",
                        "usage": {"input_tokens": 50, "output_tokens": 5},
                        "answers": _build_mock_answers_list(body["questions"]),
                    }
                )
            )

        decision = jev_adapter.ask_pack(
            {"task": "vision_12q"},
            questions,
            assets={"screen": raw_png},
            enable_images=True,
            opener=fake_opener,
            receipt_ledger_path=self.ledger_path,
        )

        self.assertEqual(decision.status, "ok")
        self.assertGreaterEqual(len(batch_sizes), 3)
        self.assertTrue(all(1 <= n <= 4 for n in batch_sizes), f"unexpected batch_sizes={batch_sizes}")
        self.assertEqual(sum(batch_sizes), 12)

        merged_answers = decision.answer["answers"]
        self.assertIsInstance(merged_answers, list)
        self.assertEqual([a["id"] for a in merged_answers], [q["id"] for q in questions])
        self.assertEqual(decision.input_tokens, 50 * len(batch_sizes))
        self.assertEqual(decision.output_tokens, 5 * len(batch_sizes))
        self.assertEqual(decision.attempts, len(batch_sizes))
        self.assertTrue(decision.receipt_emitted)
        self.assertTrue(jev_receipts.verify_receipt_chain(self.ledger_path)["ok"])

    # Scenario 6c: Text-only (non-vision) 6q ask_pack is NOT proactively chunked
    def test_scenario_6_text_only_6q_is_not_proactively_chunked(self) -> None:
        questions = _make_questions(6, q_type="noul")
        calls: list[list[str]] = []

        def fake_opener(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            calls.append(list(body["questions"].keys()))
            return _FakeHTTPResponse(
                json.dumps(
                    {
                        "model": "jev-1.16.0",
                        "usage": {"input_tokens": 80, "output_tokens": 12},
                        "answers": _build_mock_answers_dict(body["questions"]),
                    }
                )
            )

        decision = jev_adapter.ask_pack(
            {"task": "text_only_6q"},
            questions,
            enable_images=False,
            opener=fake_opener,
            receipt_ledger_path=self.ledger_path,
        )

        self.assertEqual(decision.status, "ok")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0], [q["id"] for q in questions])
        self.assertEqual(decision.attempts, 1)
        self.assertEqual(decision.input_tokens, 80)
        self.assertEqual(decision.output_tokens, 12)
        self.assertTrue(decision.receipt_emitted)
        self.assertTrue(jev_receipts.verify_receipt_chain(self.ledger_path)["ok"])

    # Scenario 7: Reactive HTTP 400 max_tokens_exceeded bisects [4] -> [2, 2]
    def test_scenario_7_reactive_http_400_max_tokens_exceeded_bisects(self) -> None:
        raw_png = _make_png(512, 512)
        questions = _make_questions(4, q_type="noul")
        seen_batches: list[list[str]] = []

        def fake_opener(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            qids = list(body["questions"].keys())
            seen_batches.append(qids)
            if len(qids) > 2:
                raise _make_http_error(
                    400,
                    json.dumps({"detail": {"error_type": "max_tokens_exceeded"}}),
                )
            return _FakeHTTPResponse(
                json.dumps(
                    {
                        "model": "jev-1.16.0",
                        "usage": {"input_tokens": 110, "output_tokens": 22},
                        "answers": _build_mock_answers_dict(body["questions"]),
                    }
                )
            )

        decision = jev_adapter.ask_pack(
            {"task": "reactive_bisect"},
            questions,
            assets={"img": raw_png},
            enable_images=True,
            max_retries=0,
            opener=fake_opener,
            receipt_ledger_path=self.ledger_path,
        )

        self.assertEqual(decision.status, "ok")
        self.assertEqual(seen_batches, [["q1", "q2", "q3", "q4"], ["q1", "q2"], ["q3", "q4"]])
        self.assertEqual(list(decision.answer["answers"].keys()), ["q1", "q2", "q3", "q4"])
        self.assertEqual(decision.attempts, 3)  # 1 failed 4q + 1 left 2q + 1 right 2q
        self.assertEqual(decision.input_tokens, 220)
        self.assertEqual(decision.output_tokens, 44)
        self.assertEqual(decision.answer["usage"]["input_tokens"], 220)
        self.assertEqual(decision.answer["usage"]["output_tokens"], 44)
        self.assertTrue(decision.receipt_emitted)
        self.assertTrue(jev_receipts.verify_receipt_chain(self.ledger_path)["ok"])

    # Scenario 7b: Unrelated HTTP 400 error does NOT bisect
    def test_scenario_7_non_max_tokens_http_400_does_not_bisect(self) -> None:
        raw_png = _make_png(512, 512)
        questions = _make_questions(4, q_type="noul")
        call_count = 0

        def fake_opener(req, timeout=None):
            nonlocal call_count
            call_count += 1
            raise _make_http_error(
                400,
                json.dumps({"detail": {"error_type": "invalid_schema"}}),
            )

        decision = jev_adapter.ask_pack(
            {"task": "non_token_400"},
            questions,
            assets={"img": raw_png},
            enable_images=True,
            max_retries=0,
            opener=fake_opener,
            receipt_ledger_path=self.ledger_path,
        )

        self.assertEqual(call_count, 1)
        self.assertEqual(decision.status, "invalid")
        self.assertEqual(decision.fallback_reason, "http_400")
        self.assertEqual(decision.attempts, 1)

    # Scenario 8: Single-question HTTP 400 max_tokens_exceeded terminates cleanly
    def test_scenario_8_single_question_http_400_max_tokens_exceeded_no_loop(self) -> None:
        raw_png = _make_png(512, 512)
        questions = _make_questions(1, q_type="noul")
        call_count = 0

        def fake_opener(req, timeout=None):
            nonlocal call_count
            call_count += 1
            raise _make_http_error(
                400,
                json.dumps({"detail": {"error_type": "max_tokens_exceeded"}}),
            )

        decision = jev_adapter.ask_pack(
            {"task": "single_q_400"},
            questions,
            assets={"img": raw_png},
            enable_images=True,
            max_retries=0,
            opener=fake_opener,
            receipt_ledger_path=self.ledger_path,
        )

        self.assertEqual(call_count, 1)
        self.assertEqual(decision.status, "invalid")
        self.assertEqual(decision.fallback_reason, "http_400")
        self.assertEqual(decision.attempts, 1)
        self.assertTrue(decision.receipt_emitted)
        self.assertTrue(jev_receipts.verify_receipt_chain(self.ledger_path)["ok"])


if __name__ == "__main__":
    unittest.main()
