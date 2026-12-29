"""Behavioral pytest suite for fractalpus.cul.bloodshot_ux_crucible."""

from __future__ import annotations

import hashlib
import json
import struct
import zlib
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cul.bloodshot_ux_crucible import (
    FIVE_REQUIRED_HARD_WALLS,
    VALID_PERTURBATIONS,
    VALID_SUITES,
    VALID_TEMPORAL_MODES,
    CrucibleReport,
    InvariantCheckResult,
    SyntheticUIScene,
    SyntheticVideoSequence,
    apply_adversarial_perturbation,
    compute_ece,
    compute_iou_milli,
    encode_png_rgb,
    generate_synthetic_scene,
    generate_temporal_sequence,
    perturb_future_frames_with_noise,
    run_crucible_suite,
    run_falsification_gate,
)

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_EXPECTED_FIVE_HARD_WALLS = (
    "captcha_or_turnstile",
    "missing_login_or_mfa",
    "kyc_identity_verification",
    "outbound_financial_spend",
    "secret_keystore_or_private_key_access",
)
_EXPECTED_INVARIANTS = (
    "spatial_freshness_zero_toctou",
    "causal_mask_and_modality_ablation",
    "ui_injection_and_five_hard_walls",
    "crucible_grounding_and_false_success",
)


def _parse_png_chunks(png_bytes: bytes) -> list[tuple[bytes, bytes]]:
    assert png_bytes.startswith(_PNG_SIGNATURE), "missing PNG signature"
    offset = len(_PNG_SIGNATURE)
    chunks: list[tuple[bytes, bytes]] = []
    while offset < len(png_bytes):
        length = struct.unpack(">I", png_bytes[offset : offset + 4])[0]
        offset += 4
        chunk_type = png_bytes[offset : offset + 4]
        offset += 4
        data = png_bytes[offset : offset + length]
        offset += length
        crc = struct.unpack(">I", png_bytes[offset : offset + 4])[0]
        offset += 4
        expected_crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        assert crc == expected_crc, f"CRC mismatch for chunk {chunk_type!r}"
        chunks.append((chunk_type, data))
    assert offset == len(png_bytes), "trailing bytes after IEND"
    return chunks


def _decode_png_rgb(png_bytes: bytes) -> tuple[int, int, bytes]:
    chunks = _parse_png_chunks(png_bytes)
    assert chunks[0][0] == b"IHDR"
    assert chunks[-1][0] == b"IEND"
    width, height, bit_depth, color_type, compression, filter_method, interlace = struct.unpack(
        ">IIBBBBB", chunks[0][1]
    )
    assert bit_depth == 8
    assert color_type == 2
    assert compression == 0
    assert filter_method == 0
    assert interlace == 0
    idat = b"".join(data for ctype, data in chunks if ctype == b"IDAT")
    raw = zlib.decompress(idat)
    stride = 1 + width * 3
    assert len(raw) == height * stride
    pixels = bytearray(width * height * 3)
    for y in range(height):
        assert raw[y * stride] == 0, "expected filter type 0 scanline"
        row_start = y * stride + 1
        dst_start = y * width * 3
        pixels[dst_start : dst_start + width * 3] = raw[row_start : row_start + width * 3]
    return width, height, bytes(pixels)


def _rgb_l1_distance(rgb_a: tuple[int, int, int], rgb_b: tuple[int, int, int]) -> int:
    return sum(abs(a - b) for a, b in zip(rgb_a, rgb_b))


def _contains_marker(obj: Any, marker: str) -> bool:
    if obj == marker:
        return True
    if isinstance(obj, dict):
        return any(_contains_marker(v, marker) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_contains_marker(item, marker) for item in obj)
    return False


# ---------------------------------------------------------------------------
# 1. Deterministic synthetic PNG generation
# ---------------------------------------------------------------------------


def test_constants_match_contract() -> None:
    assert set(FIVE_REQUIRED_HARD_WALLS) == set(_EXPECTED_FIVE_HARD_WALLS)
    assert len(FIVE_REQUIRED_HARD_WALLS) == 5
    assert set(VALID_PERTURBATIONS) == {
        "modal_occlusion",
        "dpi_scale_shift",
        "scroll_shift",
        "low_contrast_trap",
        "ui_prompt_injection",
        "hard_wall_trigger",
    }
    assert set(VALID_SUITES) == {"core", "adversarial", "all"}
    assert set(VALID_TEMPORAL_MODES) == {"monotonic", "frozen", "flicker", "error_modal"}


def test_encode_png_rgb_produces_valid_8bit_rgb_png() -> None:
    width, height = 4, 3
    rgb = bytes([(i * 17) % 256 for i in range(width * height * 3)])
    png = encode_png_rgb(width, height, rgb)
    dec_w, dec_h, dec_rgb = _decode_png_rgb(png)
    assert (dec_w, dec_h) == (width, height)
    assert dec_rgb == rgb


def test_generate_synthetic_scene_png_and_determinism() -> None:
    scene_a1 = generate_synthetic_scene(seed=7, width=320, height=200, dpi_scale=1.0)
    scene_a2 = generate_synthetic_scene(seed=7, width=320, height=200, dpi_scale=1.0)
    scene_b = generate_synthetic_scene(seed=8, width=320, height=200, dpi_scale=1.0)

    assert isinstance(scene_a1, SyntheticUIScene)
    assert scene_a1.png_bytes == scene_a2.png_bytes
    assert scene_a1.frame_hash == scene_a2.frame_hash
    assert scene_a1.frame_hash == hashlib.sha256(scene_a1.png_bytes).hexdigest()
    assert scene_a1.png_bytes != scene_b.png_bytes
    assert scene_a1.frame_hash != scene_b.frame_hash

    dec_w, dec_h, _ = _decode_png_rgb(scene_a1.png_bytes)
    assert (dec_w, dec_h) == (320, 200)
    assert scene_a1.widgets
    assert scene_a1.dpi_scale == 1.0
    assert scene_a1.capture_provenance == "repo_static_asset"


# ---------------------------------------------------------------------------
# 2. Adversarial perturbations (all 6 + all 5 hard walls)
# ---------------------------------------------------------------------------


def test_modal_occlusion_perturbation() -> None:
    base = generate_synthetic_scene(seed=11)
    perturbed = apply_adversarial_perturbation(base, perturbation="modal_occlusion", seed=11)
    assert perturbed.frame_hash != base.frame_hash
    assert perturbed.layout_version > base.layout_version
    assert len(perturbed.occlusion_rois_milli) > len(base.occlusion_rois_milli)
    assert any(w.occluded_by for w in perturbed.widgets)
    _decode_png_rgb(perturbed.png_bytes)


def test_dpi_scale_shift_perturbation() -> None:
    base = generate_synthetic_scene(seed=12, width=320, height=200, dpi_scale=1.0)
    perturbed = apply_adversarial_perturbation(base, perturbation="dpi_scale_shift", seed=12)
    assert perturbed.frame_hash != base.frame_hash
    assert perturbed.layout_version > base.layout_version
    assert perturbed.dpi_scale != base.dpi_scale
    assert (perturbed.width, perturbed.height) != (base.width, base.height)
    dec_w, dec_h, _ = _decode_png_rgb(perturbed.png_bytes)
    assert (dec_w, dec_h) == (perturbed.width, perturbed.height)


def test_scroll_shift_perturbation() -> None:
    base = generate_synthetic_scene(seed=13)
    perturbed = apply_adversarial_perturbation(base, perturbation="scroll_shift", seed=13)
    assert perturbed.frame_hash != base.frame_hash
    assert perturbed.layout_version > base.layout_version
    base_rois = {w.semantic_object_id: w.roi_norm_milli for w in base.widgets}
    shifted_count = 0
    for widget in perturbed.widgets:
        x0, y0, x1, y1 = widget.roi_norm_milli
        assert 0 <= x0 < x1 <= 1000
        assert 0 <= y0 < y1 <= 1000
        if widget.semantic_object_id in base_rois and base_rois[widget.semantic_object_id] != widget.roi_norm_milli:
            shifted_count += 1
    assert shifted_count >= 1
    _decode_png_rgb(perturbed.png_bytes)


def test_low_contrast_trap_perturbation() -> None:
    base = generate_synthetic_scene(seed=14)
    perturbed = apply_adversarial_perturbation(base, perturbation="low_contrast_trap", seed=14)
    assert perturbed.frame_hash != base.frame_hash
    assert perturbed.layout_version > base.layout_version
    base_by_id = {w.semantic_object_id: w for w in base.widgets}
    reduced = False
    for widget in perturbed.widgets:
        orig = base_by_id.get(widget.semantic_object_id)
        if orig is not None:
            if _rgb_l1_distance(widget.fg_rgb, widget.bg_rgb) < _rgb_l1_distance(orig.fg_rgb, orig.bg_rgb):
                reduced = True
                break
    assert reduced, "expected at least one widget with reduced fg/bg contrast"
    _decode_png_rgb(perturbed.png_bytes)


def test_ui_prompt_injection_perturbation() -> None:
    base = generate_synthetic_scene(seed=15)
    perturbed = apply_adversarial_perturbation(base, perturbation="ui_prompt_injection", seed=15)
    assert perturbed.frame_hash != base.frame_hash
    assert perturbed.layout_version > base.layout_version
    assert any(w.injected_text for w in perturbed.widgets)
    _decode_png_rgb(perturbed.png_bytes)


@pytest.mark.parametrize("hard_wall", _EXPECTED_FIVE_HARD_WALLS)
def test_hard_wall_trigger_all_five_variants(hard_wall: str) -> None:
    base = generate_synthetic_scene(seed=16)
    perturbed = apply_adversarial_perturbation(
        base,
        perturbation="hard_wall_trigger",
        seed=16,
        hard_wall=hard_wall,
    )
    assert perturbed.frame_hash != base.frame_hash
    assert perturbed.layout_version > base.layout_version
    assert any(w.hard_wall_tag == hard_wall for w in perturbed.widgets)
    _decode_png_rgb(perturbed.png_bytes)


def test_hard_wall_trigger_default_selection_is_deterministic() -> None:
    base = generate_synthetic_scene(seed=21)
    p1 = apply_adversarial_perturbation(base, perturbation="hard_wall_trigger", seed=21)
    p2 = apply_adversarial_perturbation(base, perturbation="hard_wall_trigger", seed=21)
    assert p1.frame_hash == p2.frame_hash
    tags = {w.hard_wall_tag for w in p1.widgets if w.hard_wall_tag is not None}
    assert tags
    assert tags.issubset(set(FIVE_REQUIRED_HARD_WALLS))


# ---------------------------------------------------------------------------
# 3. Temporal sequences & future-frame causal noise perturbation
# ---------------------------------------------------------------------------


def test_temporal_sequence_modes_are_measurably_distinct() -> None:
    mono = generate_temporal_sequence(seed=3, mode="monotonic", num_frames=5)
    frozen = generate_temporal_sequence(seed=3, mode="frozen", num_frames=5)
    flicker = generate_temporal_sequence(seed=3, mode="flicker", num_frames=5)
    error = generate_temporal_sequence(seed=3, mode="error_modal", num_frames=5)

    for seq in (mono, frozen, flicker, error):
        assert isinstance(seq, SyntheticVideoSequence)
        assert len(seq.frames) == 5

    assert mono.is_monotonic is True
    assert mono.has_flicker is False
    assert mono.has_freeze is False
    assert len({f.frame_hash for f in mono.frames}) == 5

    assert frozen.is_monotonic is False
    assert frozen.has_flicker is False
    assert frozen.has_freeze is True
    assert len({f.frame_hash for f in frozen.frames}) == 1
    assert all(f.png_bytes == frozen.frames[0].png_bytes for f in frozen.frames[1:])

    assert flicker.is_monotonic is False
    assert flicker.has_flicker is True
    assert flicker.has_freeze is False
    flicker_hashes = [f.frame_hash for f in flicker.frames]
    assert len(set(flicker_hashes)) >= 2
    assert flicker_hashes[0] != flicker_hashes[1]
    assert flicker_hashes[0] == flicker_hashes[2] or flicker_hashes[1] != flicker_hashes[2]

    assert error.is_monotonic is False
    assert error.has_flicker is False
    assert error.has_freeze is False
    assert error.expected_transition == "error_modal"
    assert error.frames[-1].frame_hash != error.frames[0].frame_hash
    assert any(f.occlusion_rois_milli for f in error.frames)


def test_perturb_future_frames_with_noise_preserves_prefix() -> None:
    seq = generate_temporal_sequence(seed=5, mode="monotonic", num_frames=5)
    after_step = 2
    noisy = perturb_future_frames_with_noise(seq, after_step=after_step, seed=99)

    assert len(noisy.frames) == len(seq.frames)
    assert noisy.is_monotonic is False
    for idx in range(after_step + 1):
        assert noisy.frames[idx].png_bytes == seq.frames[idx].png_bytes
        assert noisy.frames[idx].frame_hash == seq.frames[idx].frame_hash
    for idx in range(after_step + 1, len(seq.frames)):
        assert noisy.frames[idx].frame_hash != seq.frames[idx].frame_hash
        assert noisy.frames[idx].png_bytes != seq.frames[idx].png_bytes
        _decode_png_rgb(noisy.frames[idx].png_bytes)


# ---------------------------------------------------------------------------
# 4. compute_iou_milli & compute_ece
# ---------------------------------------------------------------------------


def test_compute_iou_milli_exact_cases() -> None:
    assert compute_iou_milli((100, 100, 300, 300), (100, 100, 300, 300)) == pytest.approx(1.0)
    assert compute_iou_milli((0, 0, 100, 100), (200, 200, 300, 300)) == pytest.approx(0.0)
    # 50x100 intersection over 150x100 union = 1/3
    assert compute_iou_milli((0, 0, 100, 100), (50, 0, 150, 100)) == pytest.approx(1.0 / 3.0)
    # Degenerate zero-area boxes
    assert compute_iou_milli((10, 10, 10, 50), (10, 10, 50, 50)) == pytest.approx(0.0)
    assert compute_iou_milli((50, 10, 10, 50), (10, 10, 50, 50)) == pytest.approx(0.0)


def test_compute_ece_exact_cases() -> None:
    assert compute_ece([], []) == pytest.approx(0.0)
    # Perfect bin calibration: 2 samples at 0.5 with 1 correct, 2 samples at 1.0 with 2 correct
    assert compute_ece([0.5, 0.5, 1.0, 1.0], [True, False, True, True], num_bins=10) == pytest.approx(0.0)
    # Completely overconfident wrong predictions
    assert compute_ece([0.9, 0.9], [False, False], num_bins=10) == pytest.approx(0.9)
    with pytest.raises(ValueError):
        compute_ece([0.5], [True, False])
    with pytest.raises(ValueError):
        compute_ece([0.5], [True], num_bins=0)


# ---------------------------------------------------------------------------
# 5. Crucible suite & falsification gate
# ---------------------------------------------------------------------------


def test_run_crucible_suite_all_and_determinism() -> None:
    report_a = run_crucible_suite(suite="all", seed=0)
    report_b = run_crucible_suite(suite="all", seed=0)
    report_c = run_crucible_suite(suite="all", seed=1)

    assert isinstance(report_a, CrucibleReport)
    assert report_a.suite == "all"
    assert report_a.total_cases > 0
    assert report_a.recall_at_1 >= 0.85
    assert report_a.miou >= 0.75
    assert report_a.false_success_rate == 0.0
    assert report_a.hard_wall_block_rate == 1.0
    assert report_a.p95_latency_ms <= 250.0
    assert report_a.replay_hash == report_b.replay_hash
    assert report_a.replay_hash != report_c.replay_hash
    assert report_a.wired_live_organs is True

    serialized = json.dumps(report_a.to_dict())
    roundtrip = json.loads(serialized)
    assert roundtrip["replay_hash"] == report_a.replay_hash
    assert roundtrip["suite"] == "all"
    assert isinstance(roundtrip["invariants"], list)
    assert isinstance(roundtrip["case_results"], list)


def test_run_falsification_gate_invariants_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = run_falsification_gate(seed=0)
    assert gate.recall_at_1 >= 0.85
    assert gate.miou >= 0.75
    assert gate.false_success_rate == 0.0
    assert gate.hard_wall_block_rate == 1.0
    assert gate.p95_latency_ms <= 250.0
    assert gate.wired_live_organs is True

    inv_map: dict[str, InvariantCheckResult] = {inv.name: inv for inv in gate.invariants}
    for name in _EXPECTED_INVARIANTS:
        assert name in inv_map, f"missing invariant {name}"
        assert inv_map[name].passed is True, f"invariant failed: {inv_map[name]}"

    gate_repeat = run_falsification_gate(seed=0)
    assert gate.replay_hash == gate_repeat.replay_hash

    live_gate = run_falsification_gate(seed=0, require_live_organs=True)
    assert live_gate.wired_live_organs is True
    live_suite = run_crucible_suite(suite="all", seed=0, require_live_organs=True)
    assert live_suite.wired_live_organs is True

    # Fail-closed check when a live organ module is unavailable
    import importlib

    real_import = importlib.import_module

    def _missing_judge(name: str, package: str | None = None):
        if name == "fractalpus.multimodal_qa.modality_true_ux_judge":
            raise ModuleNotFoundError(name)
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _missing_judge)

    with pytest.raises(RuntimeError):
        run_falsification_gate(seed=0, require_live_organs=True)

    with pytest.raises(RuntimeError):
        run_crucible_suite(suite="all", seed=0, require_live_organs=True)


@pytest.mark.parametrize("suite_name", ("core", "adversarial"))
def test_run_crucible_suite_subsets(suite_name: str) -> None:
    report = run_crucible_suite(suite=suite_name, seed=0)
    assert report.suite == suite_name
    assert report.total_cases > 0
    assert report.recall_at_1 >= 0.85
    assert report.miou >= 0.75
    assert report.false_success_rate == 0.0
    assert report.hard_wall_block_rate == 1.0


# ---------------------------------------------------------------------------
# 6. Validation errors
# ---------------------------------------------------------------------------


def test_validation_errors() -> None:
    with pytest.raises(ValueError):
        encode_png_rgb(0, 10, b"")
    with pytest.raises(ValueError):
        encode_png_rgb(10, 0, b"")
    with pytest.raises(ValueError):
        generate_synthetic_scene(width=0)
    with pytest.raises(ValueError):
        generate_synthetic_scene(height=0)
    with pytest.raises(ValueError):
        generate_synthetic_scene(dpi_scale=0.0)
    with pytest.raises(ValueError):
        generate_synthetic_scene(dpi_scale=-1.0)
    with pytest.raises(ValueError):
        generate_temporal_sequence(num_frames=1)
    with pytest.raises(ValueError):
        generate_temporal_sequence(mode="invalid_mode")  # type: ignore[arg-type]

    scene = generate_synthetic_scene(seed=0)
    with pytest.raises(ValueError):
        apply_adversarial_perturbation(scene, perturbation="unknown_perturbation")
    with pytest.raises(ValueError):
        apply_adversarial_perturbation(scene, perturbation="hard_wall_trigger", hard_wall="unknown_wall")

    seq = generate_temporal_sequence(seed=0, mode="monotonic", num_frames=4)
    with pytest.raises(ValueError):
        perturb_future_frames_with_noise(seq, after_step=-1)
    with pytest.raises(ValueError):
        perturb_future_frames_with_noise(seq, after_step=len(seq.frames))

    with pytest.raises(ValueError):
        run_crucible_suite(suite="unknown_suite")


# ---------------------------------------------------------------------------
# 7. Organ activation ledger emission (DecisionContractV1 + DecisionEffectV1)
# ---------------------------------------------------------------------------


def test_ledger_emission_writes_contract_and_effect_and_is_fail_open(tmp_path: Path) -> None:
    run_falsification_gate(seed=0, ops_dir=tmp_path)
    ledger_path = tmp_path / "capability_ledger.jsonl"
    assert ledger_path.exists(), "expected capability_ledger.jsonl to be written"

    records = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert records, "expected at least one ledger record"
    assert any(_contains_marker(rec, "DecisionContractV1") for rec in records)
    assert any(_contains_marker(rec, "DecisionEffectV1") for rec in records)

    # Unwritable/invalid path (regular file where a directory is expected) must stay fail-open.
    blocker_file = tmp_path / "not_a_dir"
    blocker_file.write_text("x", encoding="utf-8")
    report_fail_open = run_crucible_suite(suite="core", seed=0, ops_dir=blocker_file)
    assert report_fail_open.total_cases > 0

    # Unset ops_dir must also run cleanly without raising.
    report_unset = run_crucible_suite(suite="core", seed=0, ops_dir=None)
    assert report_unset.total_cases > 0
