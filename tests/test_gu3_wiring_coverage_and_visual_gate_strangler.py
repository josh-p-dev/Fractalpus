"""GU-3 #9202 (Epic #9193) strangler-fig extraction tests for:
- ``fractalpus/organ_probes/subpackage_wiring_coverage.py`` -> ``fractalpus/strangler_cells/wiring_coverage_helpers.py``
- ``fractalpus/multimodal_qa/visual_gate.py`` -> ``fractalpus/strangler_cells/visual_gate_helpers.py``
"""

from __future__ import annotations

import struct
import subprocess
import sys
import zlib
from pathlib import Path

from fractalpus.multimodal_qa import visual_gate
from fractalpus.organ_probes import subpackage_wiring_coverage as swc
from fractalpus.strangler_cells import (
    visual_gate_helpers,
    wiring_coverage_helpers,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _line_count(rel_path: str) -> int:
    return len((REPO_ROOT / rel_path).read_text(encoding="utf-8").splitlines())


def _make_png(width: int, height: int, rows: list[bytes], *, color_type: int = 2) -> bytes:
    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    raw = b"".join(b"\x00" + row for row in rows)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw))
        + _chunk(b"IEND", b"")
    )


def test_helper_cells_exist_and_under_800_loc() -> None:
    wiring_loc = _line_count("fractalpus/strangler_cells/wiring_coverage_helpers.py")
    visual_loc = _line_count("fractalpus/strangler_cells/visual_gate_helpers.py")
    assert 200 <= wiring_loc < 800, f"wiring_coverage_helpers.py LOC={wiring_loc}"
    assert 200 <= visual_loc < 800, f"visual_gate_helpers.py LOC={visual_loc}"


def test_monoliths_measurably_shrank() -> None:
    swc_loc = _line_count("fractalpus/organ_probes/subpackage_wiring_coverage.py")
    vg_loc = _line_count("fractalpus/multimodal_qa/visual_gate.py")
    assert swc_loc <= 2165 - 500, f"subpackage_wiring_coverage.py did not shrink enough: {swc_loc} (pre=2165)"
    assert vg_loc <= 2143 - 500, f"visual_gate.py did not shrink enough: {vg_loc} (pre=2143)"


def test_zero_circular_imports_in_fresh_process() -> None:
    code = (
        "import sys; "
        "import fractalpus.strangler_cells.wiring_coverage_helpers as w; "
        "import fractalpus.strangler_cells.visual_gate_helpers as v; "
        "assert 'fractalpus.organ_probes.subpackage_wiring_coverage' not in sys.modules; "
        "assert 'fractalpus.multimodal_qa.visual_gate' not in sys.modules; "
        "assert hasattr(w, 'extract_imported_nodes_from_source'); "
        "assert hasattr(v, 'decode_png_luminances_raw'); "
        "import fractalpus.organ_probes.subpackage_wiring_coverage; "
        "import fractalpus.multimodal_qa.visual_gate"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"


def test_strangler_cells_init_unmodified_vs_origin_main() -> None:
    proc = subprocess.run(
        ["git", "diff", "--name-only", "origin/main", "--", "fractalpus/strangler_cells/__init__.py"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == ""


def test_wiring_coverage_delegates_and_preserves_parity(tmp_path: Path) -> None:
    assert swc._schema_fingerprint is wiring_coverage_helpers.schema_fingerprint
    assert swc._discover_subpackages is wiring_coverage_helpers.discover_subpackages
    assert swc._discover_top_level_modules is wiring_coverage_helpers.discover_top_level_modules
    assert swc._discover_scripts is wiring_coverage_helpers.discover_scripts
    assert swc._iter_py_files is wiring_coverage_helpers.iter_py_files
    assert swc._extract_test_subpackages_fast is wiring_coverage_helpers.extract_test_subpackages_fast
    assert swc._merge_backlog_entry is wiring_coverage_helpers.merge_backlog_entry
    assert swc._pick_higher_verified_state is wiring_coverage_helpers.pick_higher_verified_state
    assert swc._wiring_tree_fingerprint is wiring_coverage_helpers.wiring_tree_fingerprint

    # Build minimal synthetic repo to exercise delegated discovery + import extraction + audit.
    pkg = tmp_path / "fractalpus"
    alpha = pkg / "alpha"
    alpha.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (alpha / "__init__.py").write_text("", encoding="utf-8")
    (alpha / "core.py").write_text("def run() -> int:\n    return 1\n", encoding="utf-8")
    (pkg / "cli.py").write_text("from fractalpus.alpha import core\n", encoding="utf-8")

    discovered = swc._discover_subpackages(tmp_path)
    assert discovered == ["alpha"]

    nodes = wiring_coverage_helpers.extract_imported_nodes_from_source(
        "from fractalpus.alpha import core\nimport scripts.helper\n",
        ("fractalpus", "cli.py"),
        frozenset({"alpha"}),
        frozenset({"cli"}),
        frozenset({"helper"}),
    )
    assert nodes == {"pkg:alpha", "script:helper"}

    report = swc.audit_subpackage_wiring(tmp_path)
    assert report["counts"]["total"] == 1
    assert report["unit_only_unwired"] == []
    assert report["cli_only_shelfware"] == []
    assert report["wired_in_default_loop"] == ["alpha"]


def test_visual_gate_delegates_and_preserves_parity(tmp_path: Path) -> None:
    assert visual_gate._is_finite_number is visual_gate_helpers.is_finite_number
    assert visual_gate._srgb_to_linear is visual_gate_helpers.srgb_to_linear
    assert visual_gate._relative_luminance is visual_gate_helpers.relative_luminance
    assert visual_gate._contrast_ratio is visual_gate_helpers.contrast_ratio
    assert visual_gate._paeth_predictor is visual_gate_helpers.paeth_predictor
    assert visual_gate._unfilter_scanlines is visual_gate_helpers.unfilter_scanlines
    assert visual_gate._sample_luminances is visual_gate_helpers.sample_luminances
    assert visual_gate._parse_css_color is visual_gate_helpers.parse_css_color
    assert visual_gate._inspect_css_block is visual_gate_helpers.inspect_css_block
    assert visual_gate._HTMLQAInspector is visual_gate_helpers.HTMLQAInspector
    assert visual_gate._detect_asset_type is visual_gate_helpers.detect_asset_type
    assert visual_gate._decode_png_luminances_raw is visual_gate_helpers.decode_png_luminances_raw

    # CSS & contrast parity
    assert visual_gate._parse_css_color("#fff") == (255.0, 255.0, 255.0, 1.0)
    assert visual_gate._parse_css_color("rgb(0, 0, 0)") == (0.0, 0.0, 0.0, 1.0)
    black_lum = visual_gate._relative_luminance(0.0, 0.0, 0.0)
    white_lum = visual_gate._relative_luminance(1.0, 1.0, 1.0)
    assert round(visual_gate._contrast_ratio(white_lum, black_lum), 2) == 21.0

    # PNG inspection + frame diff parity
    row_dark = b"\x00\x00\x00" * 16
    row_light = b"\xff\xff\xff" * 16
    png_a = _make_png(16, 16, [row_dark] * 8 + [row_light] * 8)
    png_b = _make_png(16, 16, [row_light] * 8 + [row_dark] * 8)

    insp = visual_gate.inspect_png_bytes(png_a)
    assert insp["ok"] is True
    assert insp["dimensions"] == (16, 16)
    assert insp["contrast_ratio"] == 21.0

    diff = visual_gate.compute_frame_diff_metrics(png_a, png_b)
    assert diff["ok"] is True
    assert diff["changed_pixel_ratio"] == 1.0
    assert diff["mean_abs_diff"] == 1.0

    # HTML inspection parity
    html = (
        '<html lang="en"><head><meta name="viewport" content="width=device-width">'
        "<title>Test</title></head>"
        '<body style="color: #000; background-color: #fff;"><p>Hello</p></body></html>'
    )
    html_res = visual_gate.inspect_html_text(html)
    assert html_res["ok"] is True
    assert html_res["contrast_ratio"] == 21.0

    # End-to-end file QA parity
    asset = tmp_path / "sample.png"
    asset.write_bytes(png_a)
    qa = visual_gate.evaluate_visual_qa(asset, enable_jev=False)
    assert qa.status == "PASS"
    assert qa.decision == "act"
