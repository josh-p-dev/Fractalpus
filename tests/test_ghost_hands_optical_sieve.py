"""Behavioral & invariant tests for the Ghost Hands Optical Sieve & Jev S1 stack.

Covers:
1. Shared-state packing law boundary math & visual token estimation (jev_s1_adapter).
2. Low-watermark wire invariants (image validation, asset ref counting, Retry-After,
   zstd window_log cap, binary multipart builder, thread-safe SearchBudget).
3. Per-question posteriors, MAD bimodal veto (G8), reversed choice debiasing (G8),
   6-state VerificationRecord, and uniform dict-state masking (S5).
4. Projective-plane ECOC (Fano-7 PG(2,2) & Singer-13 PG(2,3)), prevalence gating,
   anytime-valid stats, ContactSheetSpec guards, G7 isolated deletion, visual
   metacognition routing, and SmartScript pack validity (optical_sieve).
5. Packed JevVisualEffectVerifier, vision-first GhostHandsModalityRouter (GH-INT-006),
   and AST scan for zero invented concurrency caps (GATE-02).

All tests are 100% offline-safe (no live network calls inside pytest).
"""

from __future__ import annotations

import ast
import concurrent.futures
import json
import struct
import zlib
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.element_store import ElementStore
from fractalpus.ghost_hands.errors import AuthGateError
from fractalpus.ghost_hands.jev_verifier import JevVisualEffectVerifier
from fractalpus.ghost_hands.modality_router import GhostHandsModalityRouter, GhostHandsTier
from fractalpus.ghost_hands.native_bridge import NativeBridge
from fractalpus.ghost_hands.optical_sieve import (
    BoardTelemetry,
    ContactSheetBuilder,
    ContactSheetSpec,
    Fano7Codebook,
    IsolatedCausalVerifier,
    MassOpticalSieve,
    Singer13Codebook,
    VisualMetacognitionRouter,
    companion_noul_choice_lbf,
    conformal_e_value,
    run_pilot_calibration,
    split_crc_threshold,
    vovk_wang_average,
)
from fractalpus.ghost_hands.optical_sieve import (
    TestSupermartingale as _TestSupermartingale,
)
from fractalpus.ghost_hands.pool_scheduler import PoolScheduler
from fractalpus.ghost_hands.tier_policy import TierPolicy
from fractalpus.smartscripts import jev_s1_adapter
from fractalpus.smartscripts.jev_s1_adapter import (
    DEFAULT_CHUNK_PAYLOAD_BYTES,
    MAX_PAYLOAD_BYTES,
    SearchBudget,
    ask_s1_pack,
    build_debiased_choice_questions,
    build_multipart_form_data,
    compress_zstd_safe,
    compute_score_mad_confidence,
    count_asset_refs,
    estimate_visual_tokens,
    mask_state_images,
    parse_retry_after,
    plan_shared_state_packing,
    reconcile_debiased_choices,
    validate_image_bytes,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Helpers for synthetic valid/invalid image payloads
# ---------------------------------------------------------------------------


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_minimal_png(width: int = 8, height: int = 8, *, include_actl: bool = False) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x11\x22\x33" * width for _ in range(height))
    idat = zlib.compress(raw)
    chunks = [_png_chunk(b"IHDR", ihdr)]
    if include_actl:
        actl = struct.pack(">II", 2, 0)
        chunks.append(_png_chunk(b"acTL", actl))
    chunks.append(_png_chunk(b"IDAT", idat))
    chunks.append(_png_chunk(b"IEND", b""))
    return b"\x89PNG\r\n\x1a\n" + b"".join(chunks)


def _make_minimal_jpeg(width: int = 16, height: int = 12, *, sof_marker: int = 0xC0) -> bytes:
    # SOI + SOF0 (0xC0 baseline) or SOF2 (0xC2 progressive) + EOI
    sof_body = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    sof = bytes([0xFF, sof_marker]) + struct.pack(">H", len(sof_body) + 2) + sof_body
    return b"\xff\xd8" + sof + b"\xff\xd9"


# ---------------------------------------------------------------------------
# 1. Shared-State Packing Law Boundary Math
# ---------------------------------------------------------------------------


def test_estimate_visual_tokens_1600x900() -> None:
    assert estimate_visual_tokens(1600, 900) == 4702
    assert estimate_visual_tokens(0, 0) == 0
    with pytest.raises(ValueError):
        estimate_visual_tokens(-1, 100)


def test_packing_law_exact_boundary_and_chunking() -> None:
    # Boundary: (T - 1) * V_ref < T * (Q - 1) * V_p
    # Let T=5, Q=3, V_p=100 => RHS = 5 * 2 * 100 = 1000
    # V_ref = 249 => LHS = 4 * 249 = 996 < 1000 -> concurrent_state_shared
    shared = plan_shared_state_packing(num_pools=5, questions_per_pool=3, pool_tokens=100, ref_tokens=249)
    assert shared.strategy == "concurrent_state_shared"
    assert shared.lhs_tokens == 996
    assert shared.rhs_tokens == 1000
    assert shared.uses_by_ref_in_state == 1

    # V_ref = 250 => LHS = 4 * 250 = 1000 == RHS -> single_call_instructions
    single_eq = plan_shared_state_packing(num_pools=5, questions_per_pool=3, pool_tokens=100, ref_tokens=250)
    assert single_eq.strategy == "single_call_instructions"
    assert single_eq.lhs_tokens == 1000
    assert single_eq.rhs_tokens == 1000
    assert single_eq.uses_by_ref_in_state == 0

    # V_ref = 251 => LHS = 1004 > 1000 -> single_call_instructions
    single_gt = plan_shared_state_packing(num_pools=5, questions_per_pool=3, pool_tokens=100, ref_tokens=251)
    assert single_gt.strategy == "single_call_instructions"

    # Auto-chunking at 64k, 32k, 262k tokens and 28 MiB bytes
    chunk_64k = plan_shared_state_packing(
        num_pools=20, questions_per_pool=4, pool_tokens=4702, ref_tokens=1000, max_context_tokens=64000
    )
    assert chunk_64k.strategy == "concurrent_state_shared"
    assert chunk_64k.chunk_count == 2  # 1000 + 20*4702 = 95040 => ceil(95040/64000) = 2

    chunk_32k = plan_shared_state_packing(
        num_pools=20, questions_per_pool=4, pool_tokens=4702, ref_tokens=1000, max_context_tokens=32000
    )
    assert chunk_32k.chunk_count == 3  # ceil(95040/32000) = 3

    chunk_262k = plan_shared_state_packing(
        num_pools=60, questions_per_pool=4, pool_tokens=4702, ref_tokens=1000, max_context_tokens=262000
    )
    assert chunk_262k.chunk_count == 2  # 1000 + 60*4702 = 283120 => ceil(283120/262000) = 2

    chunk_bytes = plan_shared_state_packing(
        num_pools=2,
        questions_per_pool=3,
        pool_tokens=100,
        ref_tokens=10,
        max_payload_bytes=DEFAULT_CHUNK_PAYLOAD_BYTES,
        estimated_payload_bytes=DEFAULT_CHUNK_PAYLOAD_BYTES + 1,
    )
    assert chunk_bytes.chunk_count == 2


# ---------------------------------------------------------------------------
# 2. Low-Watermark Wire Invariants
# ---------------------------------------------------------------------------


def test_validate_image_bytes_png_jpeg_and_rejections() -> None:
    still_png = _make_minimal_png(12, 10)
    assert validate_image_bytes(still_png) == {"format": "png", "width": 12, "height": 10}

    baseline_jpg = _make_minimal_jpeg(24, 18, sof_marker=0xC0)
    assert validate_image_bytes(baseline_jpg) == {"format": "jpeg", "width": 24, "height": 18}

    apng = _make_minimal_png(12, 10, include_actl=True)
    with pytest.raises(ValueError, match="APNG"):
        validate_image_bytes(apng)

    progressive_jpg = _make_minimal_jpeg(24, 18, sof_marker=0xC2)
    with pytest.raises(ValueError, match="Progressive JPEG"):
        validate_image_bytes(progressive_jpg)


def test_count_asset_refs_and_32mib_guard() -> None:
    payload = {"items": [{"$ref": "img_1"}, {"asset_id": "img_2"}], "inline": "asset://img_1"}
    counts = count_asset_refs(
        payload,
        asset_ids=["img_1", "img_2"],
        asset_sizes={"img_1": 1024, "img_2": 2048},
    )
    assert counts["img_1"] == 2
    assert counts["img_2"] == 1

    # Missing ref (uses_by_ref == 0) must fail closed.
    with pytest.raises(ValueError, match="uses_by_ref=0"):
        count_asset_refs({"items": [{"$ref": "img_1"}]}, asset_ids=["img_1", "img_missing"])

    # Exceeding 32 MiB expanded payload must fail closed.
    with pytest.raises(ValueError, match="max_payload_bytes"):
        count_asset_refs(
            {"items": [{"$ref": "big"}]},
            asset_ids=["big"],
            asset_sizes={"big": MAX_PAYLOAD_BYTES + 1},
        )


def test_parse_retry_after_delta_and_http_date_capped() -> None:
    assert parse_retry_after(None) is None
    assert parse_retry_after("") is None
    assert parse_retry_after("3.5") == pytest.approx(3.5)
    assert parse_retry_after("45") == pytest.approx(10.0)
    assert parse_retry_after("-2") == pytest.approx(0.0)

    future_dt = datetime.now(timezone.utc) + timedelta(seconds=30)
    http_date = formatdate(future_dt.timestamp(), usegmt=True)
    assert parse_retry_after(http_date) == pytest.approx(10.0)

    past_dt = datetime.now(timezone.utc) - timedelta(seconds=5)
    past_date = formatdate(past_dt.timestamp(), usegmt=True)
    assert parse_retry_after(past_date) == pytest.approx(0.0)


def test_compress_zstd_safe_rejects_window_log_gt_23() -> None:
    with pytest.raises(ValueError, match="window_log=24"):
        compress_zstd_safe(b"hello world" * 10, window_log=24)

    compressed, encoding = compress_zstd_safe(b"hello world" * 10, window_log=22)
    assert isinstance(compressed, bytes)
    assert encoding in ("zstd", "identity")


def test_build_multipart_form_data_binary_payload() -> None:
    raw_img = _make_minimal_png(4, 4)
    body, content_type = build_multipart_form_data(
        {"model": "jev-1.16.0", "questions": [{"id": "q1", "type": "noul"}]},
        {"image_0": ("cell.png", raw_img, "image/png")},
    )
    assert content_type.startswith("multipart/form-data; boundary=")
    boundary = content_type.split("boundary=", 1)[1].encode("ascii")
    assert b"--" + boundary in body
    assert b'name="payload"' in body
    assert b'name="image_0"; filename="cell.png"' in body
    assert b"Content-Type: image/png" in body
    assert raw_img in body
    assert body.endswith(b"--" + boundary + b"--\r\n")


def test_search_budget_thread_safe_atomic() -> None:
    budget = SearchBudget(max_usd=0.05, max_calls=5)

    def _attempt(_: int) -> bool:
        if budget.try_acquire(0.01):
            budget.commit(0.01, 0.01)
            return True
        return False

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(_attempt, range(20)))

    assert sum(outcomes) == 5
    assert budget.calls_used == 5
    assert budget.spent_usd == pytest.approx(0.05)
    assert budget.exhausted is True
    assert budget.try_acquire(0.01) is False


# ---------------------------------------------------------------------------
# 3. Per-Question Posteriors, MAD Veto (G8), Debiasing (G8), S5 Dict Masking
# ---------------------------------------------------------------------------


def test_ask_s1_pack_preserves_per_question_confidences_and_6state_records() -> None:
    questions = [
        {"id": "q_hi", "type": "noul", "instructions": "High prob?"},
        {"id": "q_lo", "type": "noul", "instructions": "Low prob?"},
        {"id": "q_mid", "type": "noul", "instructions": "Uncertain prob?"},
        {
            "id": "q_bimodal",
            "type": "score",
            "instructions": "Rate clarity",
        },
        {
            "id": "q_choice",
            "type": "choice",
            "instructions": "Pick state",
            "criteria": {"ok": "OK", "fail": "Fail"},
        },
    ]

    def _fake_ask(state: Any, qs: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "answered_model": "jev-1.16.0",
            "call_id": "test-call-001",
            "input_tokens": 120,
            "output_tokens": 40,
            "answers": {
                "q_hi": {"type": "noul", "noul": 0.94},
                "q_lo": {"type": "noul", "noul": 0.12},
                "q_mid": {"type": "noul", "noul": 0.55},
                "q_bimodal": {
                    "type": "score",
                    "score": 2.0,
                    "probabilities": [0.5, 0.0, 0.0, 0.0, 0.5],
                },
                "q_choice__fwd": {"type": "choice", "probabilities": {"ok": 0.8, "fail": 0.2}},
                "q_choice__rev": {"type": "choice", "probabilities": {"ok": 0.25, "fail": 0.75}},
            },
        }

    decision = ask_s1_pack({"text": "sample"}, questions, ask_pack_fn=_fake_ask)
    assert decision.status == "ok"
    assert decision.per_question_confidences["q_hi"] == pytest.approx(0.94)
    assert decision.per_question_confidences["q_lo"] == pytest.approx(0.12)
    assert decision.per_question_confidences["q_mid"] == pytest.approx(0.55)
    assert decision.verification_records["q_hi"].state == "verified"
    assert decision.verification_records["q_lo"].state == "rejected"
    assert decision.verification_records["q_mid"].state == "uncertain"
    assert decision.verification_records["q_bimodal"].state == "bimodal_veto"
    assert decision.verification_records["q_choice"].state == "order_inconsistent"
    assert decision.verification_records["q_choice"].order_consistent is False


def test_compute_score_mad_confidence_unimodal_vs_bimodal() -> None:
    unimodal = compute_score_mad_confidence([0.0, 0.0, 0.9, 0.1, 0.0])
    assert unimodal >= 0.30
    bimodal = compute_score_mad_confidence([0.5, 0.0, 0.0, 0.0, 0.5])
    assert bimodal == pytest.approx(0.0)
    assert bimodal < 0.30


def test_debiased_choice_questions_and_reconcile() -> None:
    pair = build_debiased_choice_questions(
        {
            "id": "outcome",
            "instructions": "Classify",
            "criteria": {"a": "Option A", "b": "Option B", "c": "Option C"},
        }
    )
    assert [q["id"] for q in pair] == ["outcome__fwd", "outcome__rev"]
    assert list(pair[0]["criteria"]) == ["a", "b", "c"]
    assert list(pair[1]["criteria"]) == ["c", "b", "a"]

    consistent = reconcile_debiased_choices(
        {"a": 0.85, "b": 0.10, "c": 0.05},
        {"a": 0.80, "b": 0.12, "c": 0.08},
    )
    assert consistent["order_consistent"] is True
    assert consistent["selected_option"] == "a"

    flipped = reconcile_debiased_choices(
        {"a": 0.70, "b": 0.25, "c": 0.05},
        {"a": 0.20, "b": 0.75, "c": 0.05},
    )
    assert flipped["order_consistent"] is False
    assert flipped["forward_top"] == "a"
    assert flipped["reversed_top"] == "b"


def test_s5_mask_state_images_masks_dicts_and_bytes_uniformly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_png = _make_minimal_png(8, 8)
    img_path = tmp_path / "screen.png"
    ref_path = tmp_path / "ref.png"
    img_path.write_bytes(raw_png)
    ref_path.write_bytes(raw_png)

    seen_calls: list[bytes] = []

    def _fake_mask(data: bytes, rects: Any) -> tuple[bytes, int]:
        seen_calls.append(data)
        return b"MASKED:" + data, len(rects)

    monkeypatch.setattr(jev_s1_adapter, "_resolve_adapter_helper", lambda name: _fake_mask if name == "mask_sensitive_image_rects" else None)

    state = {
        "image_paths": [str(img_path)],
        "reference_images": [str(ref_path)],
        "image_bytes": raw_png,
        "meta": "keep-me",
    }
    masked_state, total_count = mask_state_images(state, [(0, 0, 4, 4)])
    assert total_count == 3
    assert len(seen_calls) == 3
    assert masked_state["image_bytes"].startswith(b"MASKED:")
    assert masked_state["meta"] == "keep-me"
    # Path entries must be replaced with masked temp files containing masked bytes.
    masked_img_path = Path(masked_state["image_paths"][0])
    masked_ref_path = Path(masked_state["reference_images"][0])
    assert masked_img_path != img_path
    assert masked_ref_path != ref_path
    assert masked_img_path.read_bytes().startswith(b"MASKED:")
    assert masked_ref_path.read_bytes().startswith(b"MASKED:")
    # Raw bytes state also masked uniformly.
    masked_raw, raw_count = mask_state_images(raw_png, [(0, 0, 4, 4)])
    assert raw_count == 1
    assert masked_raw.startswith(b"MASKED:")
    # Clean up temp files created by mask_state_images.
    masked_img_path.unlink(missing_ok=True)
    masked_ref_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 4. ECOC (Fano-7 & Singer-13), Prevalence Gating, Stats, ContactSheet, G7/G8
# ---------------------------------------------------------------------------


def test_fano7_codebook_youden_distance_and_1bit_correction() -> None:
    cb = Fano7Codebook()
    assert cb.num_pools == 7
    assert cb.verify_youden_balance() is True
    assert cb.min_hamming_distance() == 4

    for target in range(cb.num_items):
        clean_bits = [cb.incidence_matrix[p][target] for p in range(cb.num_pools)]
        assert cb.decode_hard(clean_bits)["positive_indices"] == [target]
        for flip_pos in range(cb.num_pools):
            corrupted = list(clean_bits)
            corrupted[flip_pos] ^= 1
            decoded = cb.decode_hard(corrupted)
            assert decoded["positive_indices"] == [target]
            assert decoded["ambiguous"] is False


def test_singer13_codebook_youden_distance_and_2bit_correction() -> None:
    cb = Singer13Codebook()
    assert cb.num_pools == 13
    assert cb.verify_youden_balance() is True
    assert cb.min_hamming_distance() == 6

    # Verify exact 1-bit error correction across every flip, and 2-bit correction
    # across every pair of flips. Note: each Singer-13 codeword has weight 4, so
    # flipping two 1-bits to 0 yields Hamming weight 2 (equidistant 2 from the
    # all-zero codeword [] and [target]), which decode_hard honestly flags as
    # ambiguous rather than fabricating a unique match; all other 2-bit flips
    # uniquely recover [target] with ambiguous=False.
    two_bit_exact = 0
    two_bit_zero_tie = 0
    for target in range(cb.num_items):
        clean_bits = [cb.incidence_matrix[p][target] for p in range(cb.num_pools)]
        assert cb.decode_hard(clean_bits)["positive_indices"] == [target]
        for p1 in range(cb.num_pools):
            c1 = list(clean_bits)
            c1[p1] ^= 1
            decoded_1 = cb.decode_hard(c1)
            assert decoded_1["positive_indices"] == [target]
            assert decoded_1["ambiguous"] is False
            for p2 in range(p1 + 1, cb.num_pools):
                c2 = list(c1)
                c2[p2] ^= 1
                decoded = cb.decode_hard(c2)
                if clean_bits[p1] == 1 and clean_bits[p2] == 1:
                    assert decoded["ambiguous"] is True
                    assert decoded["errors_corrected"] == 2
                    two_bit_zero_tie += 1
                else:
                    assert decoded["positive_indices"] == [target]
                    assert decoded["ambiguous"] is False
                    two_bit_exact += 1
    assert two_bit_zero_tie == 13 * 6  # C(4, 2) = 6 pairs of 1-bits per codeword
    assert two_bit_exact == 13 * (78 - 6)


def test_prevalence_gating_selects_ecoc_vs_direct_packed() -> None:
    items = [f"item_{i}" for i in range(50)]

    # 2 positives / 50 = 0.04 < 0.05 -> ECOC (fano7)
    rare = run_pilot_calibration(
        items,
        scorer_fn=lambda x: x in ("item_0", "item_1"),
        pilot_size=50,
    )
    assert rare.estimated_prevalence == pytest.approx(0.04)
    assert rare.use_ecoc is True
    assert rare.recommended_mode == "ecoc_fano7"

    # 0 positives / 50 = 0.0 < 0.02 -> ECOC (singer13)
    ultra_rare = run_pilot_calibration(items, scorer_fn=lambda _: False, pilot_size=50)
    assert ultra_rare.use_ecoc is True
    assert ultra_rare.recommended_mode == "ecoc_singer13"

    # 3 positives / 50 = 0.06 >= 0.05 -> direct packed batch
    common = run_pilot_calibration(
        items,
        scorer_fn=lambda x: x in ("item_0", "item_1", "item_2"),
        pilot_size=50,
    )
    assert common.estimated_prevalence == pytest.approx(0.06)
    assert common.use_ecoc is False
    assert common.recommended_mode == "direct_packed_batch"


def test_contact_sheet_spec_guards_and_png_build() -> None:
    with pytest.raises(ValueError, match="cell_width"):
        ContactSheetSpec(rows=2, cols=2, cell_width=239, cell_height=180)
    with pytest.raises(ValueError, match="rows"):
        ContactSheetSpec(rows=6, cols=5, cell_width=320, cell_height=180)
    with pytest.raises(ValueError, match="cols"):
        ContactSheetSpec(rows=5, cols=6, cell_width=320, cell_height=180)

    spec = ContactSheetSpec(rows=5, cols=5, cell_width=320, cell_height=180, output_format="PNG")
    builder = ContactSheetBuilder(spec)
    items = [(f"cell_{i}", (220, 20, 20) if i in (0, 12) else (20, 40, 200)) for i in range(25)]
    sheet = builder.build(items)
    assert sheet.width == 1600
    assert sheet.height == 900
    assert len(sheet.cell_boxes) == 25
    assert validate_image_bytes(sheet.image_bytes) == {"format": "png", "width": 1600, "height": 900}


def test_companion_noul_choice_lbf_and_anytime_stats() -> None:
    high_noul = companion_noul_choice_lbf(0.95, {"a": 0.9, "b": 0.05, "c": 0.05})
    low_noul = companion_noul_choice_lbf(0.05, {"a": 0.9, "b": 0.05, "c": 0.05})
    assert high_noul["a"] > 0.0
    assert abs(low_noul["a"]) < abs(high_noul["a"]) * 0.1

    assert conformal_e_value(0.25) == pytest.approx(1.0)
    assert vovk_wang_average([1.0, 3.0, 5.0]) == pytest.approx(3.0)

    tau = split_crc_threshold(
        calibration_scores=[0.1, 0.2, 0.3, 0.4, 0.5, 0.9, 0.95],
        calibration_labels=[0, 0, 0, 0, 0, 1, 1],
        alpha=0.2,
    )
    assert tau >= 0.5

    # TestSupermartingale must refuse optional stopping unless BOTH flags are True.
    for cond, non_param in ((False, False), (True, False), (False, True)):
        tsm = _TestSupermartingale(alpha=0.05, conditionally_calibrated=cond, non_parametric=non_param)
        tsm.update(100.0)
        with pytest.raises(ValueError, match="conditionally_calibrated=True"):
            tsm.should_stop()

    valid_tsm = _TestSupermartingale(alpha=0.05, conditionally_calibrated=True, non_parametric=True)
    valid_tsm.update(25.0)
    assert valid_tsm.should_stop() is True


def test_isolated_causal_verifier_g7_and_latin_square_g8() -> None:
    raw = b"TARGET_UNMASKED_BYTES"
    masked = b"TARGET_MASKED___BYTES"
    pair = IsolatedCausalVerifier.build_isolated_requests(
        "item_1", raw, masked_image=masked, sibling_images={"sib": b"SIB"}
    )
    b_state = pair["masked"]["state"]
    assert raw not in b_state.values()
    assert b_state["target_image"] == masked
    assert b_state["target_sha256"] != pair["unmasked"]["state"]["target_sha256"]

    rotations = IsolatedCausalVerifier.build_latin_square_rotations(["a", "b", "c"])
    assert len(rotations) == 3
    assert set(rotations[0]) == {"a", "b", "c"}
    assert rotations[1] == ("b", "c", "a")
    assert rotations[2] == ("c", "a", "b")

    res = IsolatedCausalVerifier.verify_pair(
        pair["unmasked"],
        pair["masked"],
        scorer_fn=lambda req: 0.92 if req["request_kind"] == "unmasked" else 0.12,
    )
    assert res["isolated_ok"] is True
    assert res["causal_drop"] == pytest.approx(0.80)


def test_visual_metacognition_router_and_smartscript_pack() -> None:
    router = VisualMetacognitionRouter()
    rare_t = BoardTelemetry(
        entropy=0.4, edge_density=0.3, candidate_count=100, mean_cell_width_px=320, estimated_prevalence=0.01
    )
    assert rare_t.semantic_summary()["prevalence"] == "rare"
    assert router.route(rare_t) == "ecoc_singer13"

    common_t = BoardTelemetry(
        entropy=0.4, edge_density=0.3, candidate_count=100, mean_cell_width_px=320, estimated_prevalence=0.10
    )
    assert router.route(common_t) == "direct_packed_5x5"

    small_t = BoardTelemetry(
        entropy=0.4, edge_density=0.3, candidate_count=100, mean_cell_width_px=180, estimated_prevalence=0.10
    )
    assert router.route(small_t) == "zoom_tile_wave"

    pack_path = REPO_ROOT / "smartscripts" / "packs" / "visual-mass-sieve.smartscript.json"
    pack = json.loads(pack_path.read_text(encoding="utf-8"))
    assert pack["id"] == "visual-mass-sieve"
    assert isinstance(pack.get("deopt_policy"), dict)
    assert pack["deopt_policy"]["allow_silent_heuristic_ok"] is False

    # Smoke-run MassOpticalSieve offline.
    sieve = MassOpticalSieve(pilot_size=10)
    out = sieve.run(
        [("i1", (255, 0, 0)), ("i2", (0, 0, 255))],
        pilot_scorer_fn=lambda x: x[0] == "i1",
        wave0_scorer_fn=lambda x: 0.9 if x[0] == "i1" else 0.1,
        wave1_scorer_fn=lambda req: 0.9 if req["request_kind"] == "unmasked" else 0.1,
    )
    assert len(out["candidates"]) == 1
    assert len(out["verified"]) == 1
    assert out["verified"][0]["isolated_ok"] is True


# ---------------------------------------------------------------------------
# 5. JevVisualEffectVerifier, Vision-First GhostHandsModalityRouter, AST GATE-02
# ---------------------------------------------------------------------------


def test_jev_visual_effect_verifier_fail_closed_without_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("SYSTEMONE_API_KEY", raising=False)
    verifier = JevVisualEffectVerifier()
    receipt = verifier.verify_effect({"image": b"fake"}, "Button turned green")
    assert receipt.status == "error"
    assert receipt.state == "abstained"
    assert receipt.verified is False
    assert receipt.hosted_jev_available is False
    assert receipt.execution_kind == "hosted_jev"


def test_jev_visual_effect_verifier_debiasing_g7_and_mad_veto() -> None:
    raw_png = _make_minimal_png(8, 8)
    seen_states: list[Any] = []

    def _mock_mask(data: bytes, rects: Any) -> tuple[bytes, int]:
        return b"MASKED_" + data, len(rects)

    def _fake_ask_verified(state: Any, questions: Any, **kwargs: Any) -> dict[str, Any]:
        seen_states.append(state)
        is_masked = bool(state.get("causal_masked_only")) if isinstance(state, dict) else False
        return {
            "status": "ok",
            "answered_model": "jev-1.16.0",
            "call_id": "masked-call" if is_masked else "unmasked-call",
            "input_tokens": 100,
            "output_tokens": 30,
            "answers": {
                "effect_occurred": {"type": "noul", "noul": 0.15 if is_masked else 0.92},
                "effect_choice": {"type": "choice", "choice": "no_change" if is_masked else "effect_confirmed"},
                "effect_choice_rev": {"type": "choice", "choice": "no_change" if is_masked else "effect_confirmed"},
                "effect_score": {"type": "score", "score": 0.1 if is_masked else 0.9, "mad_confidence": 0.85},
            },
        }

    verifier = JevVisualEffectVerifier(mask_fn=_mock_mask)
    receipt = verifier.verify_effect(
        {"image": raw_png},
        "Save banner visible",
        causal_mask_rect=(0, 0, 4, 4),
        ask_pack_fn=_fake_ask_verified,
    )
    assert receipt.state == "verified"
    assert receipt.verified is True
    assert receipt.order_consistent is True
    assert receipt.causal_delta_p == pytest.approx(0.77)
    assert len(seen_states) == 2
    masked_call_state = next(s for s in seen_states if s.get("causal_masked_only"))
    assert masked_call_state["image"] == b"MASKED_" + raw_png

    # Flipped choice -> order_inconsistent
    def _fake_ask_flipped(state: Any, questions: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "answered_model": "jev-1.16.0",
            "call_id": "flip-call",
            "answers": {
                "effect_occurred": {"type": "noul", "noul": 0.9},
                "effect_choice": {"type": "choice", "choice": "effect_confirmed"},
                "effect_choice_rev": {"type": "choice", "choice": "wrong_effect"},
                "effect_score": {"type": "score", "score": 0.9, "mad_confidence": 0.8},
            },
        }

    flip_receipt = verifier.verify_effect({"image": raw_png}, "Banner", ask_pack_fn=_fake_ask_flipped)
    assert flip_receipt.state == "order_inconsistent"
    assert flip_receipt.order_consistent is False
    assert flip_receipt.verified is False

    # Low MAD -> bimodal_veto
    def _fake_ask_bimodal(state: Any, questions: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "answered_model": "jev-1.16.0",
            "call_id": "mad-call",
            "answers": {
                "effect_occurred": {"type": "noul", "noul": 0.9},
                "effect_choice": {"type": "choice", "choice": "effect_confirmed"},
                "effect_choice_rev": {"type": "choice", "choice": "effect_confirmed"},
                "effect_score": {"type": "score", "score": 0.5, "mad_confidence": 0.10},
            },
        }

    mad_receipt = verifier.verify_effect({"image": raw_png}, "Banner", ask_pack_fn=_fake_ask_bimodal)
    assert mad_receipt.state == "bimodal_veto"
    assert mad_receipt.bimodal_vetoed is True
    assert mad_receipt.verified is False


def test_modality_router_vision_first_s1_and_rails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JEV_API_KEY", "test-key-offline")
    store = ElementStore(tmp_path / "elements.db")
    bridge = NativeBridge(allowed_origins=("https://app.example.com",))
    scheduler = PoolScheduler(tmp_path / "scheduler.db", paid_budget_usd=1.0)
    policy = TierPolicy()

    vision_calls = 0

    def _vision_handler(q: str, origin: str, route: str, vh: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal vision_calls
        vision_calls += 1
        return {"ok": True, "source": "jev_s1_vision", "bbox": [10, 10, 50, 50], "confidence": 0.95}

    router = GhostHandsModalityRouter(
        store,
        bridge,
        scheduler,
        vision_handler=_vision_handler,
        tier_policy=policy,
        prefer_vision_s1=True,
    )

    # Vision-first S1 executes ahead of free tiers when enabled.
    res = router.route("Submit button", app_origin="https://app.example.com", allow_vision=True)
    assert res.success is True
    assert res.selected_tier == GhostHandsTier.VISION_FALLBACK
    assert res.stats.vision_s1_first_class is True
    assert vision_calls == 1

    # allow_vision=False suppresses vision tier completely.
    res_no_vis = router.route("Submit button", app_origin="https://app.example.com", allow_vision=False)
    assert res_no_vis.selected_tier != GhostHandsTier.VISION_FALLBACK
    assert vision_calls == 1

    # Tier-B AuthGate rail is still enforced before vision runs.
    with pytest.raises(AuthGateError):
        router.route(
            "Enter password",
            app_origin="https://app.example.com",
            allow_vision=True,
            params={"login_required": True},
        )
    assert vision_calls == 1


def test_gate02_zero_invented_concurrency_caps_ast_scan() -> None:
    forbidden_prefixes = ("HARD_CAP_", "clamp_")
    forbidden_exact = {"MAX_WORKERS", "MAX_TABS"}
    targets = [
        REPO_ROOT / "fractalpus" / "smartscripts" / "jev_s1_adapter.py",
        REPO_ROOT / "fractalpus" / "ghost_hands" / "optical_sieve.py",
        REPO_ROOT / "fractalpus" / "ghost_hands" / "jev_verifier.py",
        REPO_ROOT / "fractalpus" / "ghost_hands" / "modality_router.py",
    ]
    violations: list[str] = []
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                name = node.id
            elif isinstance(node, ast.FunctionDef):
                name = node.name
            else:
                continue
            if name in forbidden_exact or (
                name.startswith(forbidden_prefixes)
                and ("CONCURRENCY" in name.upper() or name.startswith("HARD_CAP_"))
            ):
                violations.append(f"{path.name}:{getattr(node, 'lineno', 0)}:{name}")
    assert violations == [], f"GATE-02 invented concurrency cap(s) detected: {violations}"
