"""Behavioral, API-compatibility, and structural tests for HS-3 (#9361) Strangler-Fig extractions.

Covers:
- ``fractalpus/strangler_cells/disk_guard_helpers.py``
- ``fractalpus/strangler_cells/modality_true_ux_judge_helpers.py``
- Public API preservation & delegation on ``fractalpus/disk_guard.py`` and
  ``fractalpus/multimodal_qa/modality_true_ux_judge.py``
- Zero circular imports and strict ``<800 LOC`` bounds on both helper cells.
"""

from __future__ import annotations

import ast
import inspect
import pathlib
from datetime import datetime, timezone

from fractalpus import disk_guard
from fractalpus.multimodal_qa import modality_true_ux_judge as ux_judge
from fractalpus.strangler_cells import (
    disk_guard_helpers as dg_helpers,
)
from fractalpus.strangler_cells import (
    modality_true_ux_judge_helpers as ux_helpers,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _read_lines(rel_path: str) -> list[str]:
    return (REPO_ROOT / rel_path).read_text(encoding="utf-8").splitlines()


def _imported_modules(rel_path: str) -> set[str]:
    tree = ast.parse((REPO_ROOT / rel_path).read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def test_strangler_loc_bounds_and_reduction() -> None:
    dg_lines = len(_read_lines("fractalpus/disk_guard.py"))
    dg_helper_lines = len(_read_lines("fractalpus/strangler_cells/disk_guard_helpers.py"))
    ux_lines = len(_read_lines("fractalpus/multimodal_qa/modality_true_ux_judge.py"))
    ux_helper_lines = len(
        _read_lines("fractalpus/strangler_cells/modality_true_ux_judge_helpers.py")
    )

    assert dg_helper_lines < 800
    assert ux_helper_lines < 800
    assert dg_lines < 2016
    assert ux_lines < 1995


def test_strangler_cells_have_zero_circular_origin_imports() -> None:
    dg_imports = _imported_modules("fractalpus/strangler_cells/disk_guard_helpers.py")
    ux_imports = _imported_modules(
        "fractalpus/strangler_cells/modality_true_ux_judge_helpers.py"
    )
    assert "fractalpus.disk_guard" not in dg_imports
    assert "fractalpus.multimodal_qa.modality_true_ux_judge" not in ux_imports


def test_disk_guard_api_reexports_and_signatures() -> None:
    for name in dg_helpers.__all__:
        assert hasattr(disk_guard, name), f"missing re-export on disk_guard: {name}"
    assert disk_guard._parse_threshold is dg_helpers._parse_threshold
    assert disk_guard._inspect_tree is dg_helpers._inspect_tree
    assert disk_guard._discover_candidates is dg_helpers._discover_candidates
    assert "warn_gb" in inspect.signature(disk_guard.check_disk_space).parameters
    assert "block_gb" in inspect.signature(disk_guard.check_disk_space).parameters
    assert callable(disk_guard._probe_disk_usage)


def test_disk_guard_helpers_real_behavior(tmp_path: pathlib.Path) -> None:
    stamp = dg_helpers._utc_now_iso()
    parsed_dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    assert parsed_dt.tzinfo == timezone.utc

    assert dg_helpers._parse_threshold("12.5", {}, "DISK_WARN_GB", 10.0) == 12.5
    assert dg_helpers._parse_threshold(None, {"DISK_WARN_GB": "8.0"}, "DISK_WARN_GB", 10.0) == 8.0
    assert dg_helpers._parse_threshold("not-a-number", {}, "DISK_WARN_GB", 10.0) == 10.0

    parent = tmp_path / "wave_a"
    child = parent / "sub"
    sibling = tmp_path / "wave_b"
    assert dg_helpers._paths_overlap(str(parent), str(child)) is True
    assert dg_helpers._paths_overlap(str(parent), str(sibling)) is False

    assert isinstance(dg_helpers._is_legacy_wave_name("wave12_foo"), bool)
    ops_root = tmp_path / ".ops"
    ops_root.mkdir()
    assert dg_helpers._is_protected_ops_bloat_path(ops_root / "consent.json", ops_root) is not None
    assert dg_helpers._is_protected_ops_bloat_path(ops_root / "scratch_tmp_123", ops_root) is None

    sample_dir = tmp_path / "tree"
    sample_dir.mkdir()
    (sample_dir / "a.txt").write_bytes(b"hello")
    (sample_dir / "b.txt").write_bytes(b"world!")
    size_bytes, _mtime = dg_helpers._inspect_tree(sample_dir)
    assert size_bytes == 11

    dg_helpers._safe_rmtree(sample_dir)
    assert not sample_dir.exists()


def test_ux_judge_api_reexports_and_signatures() -> None:
    for name in ux_helpers.__all__:
        assert hasattr(ux_judge, name), f"missing re-export on ux_judge: {name}"
    assert ux_judge.decode_png_rgb is ux_helpers.decode_png_rgb
    assert ux_judge.encode_png_rgb is ux_helpers.encode_png_rgb
    assert ux_judge.HardwareTraceReceipt is ux_helpers.HardwareTraceReceipt
    assert ux_judge.ModalityTrueUXVerdict is ux_helpers.ModalityTrueUXVerdict
    assert ux_judge.validate_canon_law_1_trace is ux_helpers.validate_canon_law_1_trace
    assert ux_judge.verify_verdict_receipt is ux_helpers.verify_verdict_receipt
    sig = inspect.signature(ux_judge.redact_png_regions_black)
    assert len(sig.parameters) == 2


def test_ux_judge_helpers_png_codec_and_redaction_roundtrip() -> None:
    w, h = 8, 6
    pixels = bytearray()
    for y in range(h):
        for x in range(w):
            pixels.extend(((x * 30) % 256, (y * 40) % 256, 128))
    raw_png = ux_helpers.encode_png_rgb(w, h, bytes(pixels))
    dw, dh, decoded = ux_helpers.decode_png_rgb(raw_png)
    assert (dw, dh) == (w, h)
    assert decoded == bytes(pixels)

    redacted_png = ux_helpers.redact_png_regions_black(raw_png, [(0, 0, 500, 500)])
    rw, rh, r_pixels = ux_helpers.decode_png_rgb(redacted_png)
    assert (rw, rh) == (w, h)
    assert tuple(r_pixels[0:3]) == (0, 0, 0)
    assert tuple(r_pixels[((h - 1) * w + (w - 1)) * 3 : ((h - 1) * w + (w - 1)) * 3 + 3]) != (
        0,
        0,
        0,
    )


def test_ux_judge_helpers_canon_law_1_and_verdict_receipt() -> None:
    good_trace = ux_helpers.HardwareTraceReceipt(
        input_kind="mouse_click",
        event_count=3,
        trace_sha256="a" * 64,
    )
    ok, reason = ux_helpers.validate_canon_law_1_trace(good_trace, require_hardware_trace=True)
    assert ok is True
    assert reason is None

    bad_trace = ux_helpers.HardwareTraceReceipt(
        input_kind="mouse_click",
        event_count=1,
        trace_sha256="b" * 64,
        hollow_bypass_detected=True,
        bypass_driver="bpy",
    )
    bad_ok, bad_reason = ux_helpers.validate_canon_law_1_trace(
        bad_trace, require_hardware_trace=True
    )
    assert bad_ok is False
    assert bad_reason

    assert ux_helpers._detect_proxy_metadata_keys({"proxy_pass": True, "normal": 1}) == [
        "proxy_pass"
    ]
    assert ux_helpers._clamp01(-0.5) == 0.0
    assert ux_helpers._clamp01(1.8) == 1.0
    assert ux_helpers._clamp_roi_norm_milli((-5, 100, 1500, 500)) == (0, 100, 1000, 500)

    expected = ux_helpers.ExpectedVisualDelta(
        action_id="click_ok",
        expected_text_markers=("Ready",),
    )
    forbidden, missing = ux_helpers._check_text_markers("Status: Ready", expected)
    assert forbidden == []
    assert missing == []

    verdict = ux_helpers._make_verdict(
        status="verified",
        passed=True,
        modality="still",
        confidence=0.95,
        execution_kind="hardware_ui",
        replan=ux_helpers.ReplanRecommendation(action="none"),
        metrics={"changed_ratio": 0.4},
        frame_scores=[0.95],
        causal_prefix_hash="abc123",
        t0=0.0,
    )
    assert ux_helpers.verify_verdict_receipt(verdict) is True
    assert verdict.to_dict()["status"] == "verified"
