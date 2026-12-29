"""Reproducible pure-stdlib synthetic UI fixtures for ScreenSpot-Pro / OSWorld benchmarks.

Generates all PNG frames purely in memory using ``encode_png_rgb`` from
``fractalpus.cul.jev_vision_pyramid``. Zero binary PNGs or real desktop
screenshots are ever written to the repository.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import Sequence

from fractalpus.ghost_hands.grounding_cascade import (
    TIER_0_AXTREE,
    TIER_1_VISUAL_LOCAL,
    TIER_2_HOSTED_JEV,
    AXNode,
    GroundingTarget,
    parse_dense_ui_regions,
)
from fractalpus.ghost_hands.jev_vision_pyramid import encode_png_rgb

ACTION_CLICK: str = "click"
ACTION_DRAG: str = "drag"
ACTION_TYPE: str = "type"

RESOLUTION_PRESETS: dict[str, tuple[int, int]] = {
    "compact": (320, 200),
    "1080p": (1920, 1080),
    "4k": (3840, 2160),
}

DPI_PRESETS: tuple[float, ...] = (1.0, 1.5, 2.0)

BBox = tuple[int, int, int, int]
Point = tuple[int, int]
RGB = tuple[int, int, int]


@dataclass(frozen=True)
class ScreenSpotTask:
    """Single reproducible visual grounding benchmark task."""

    task_id: str
    category: str
    action: str
    description: str
    logical_size: tuple[int, int]
    dpi_scale: float
    physical_size: tuple[int, int]
    target: GroundingTarget
    ax_nodes: tuple[AXNode, ...]
    ground_truth_bbox: BBox
    ground_truth_center: Point
    image_png: bytes
    image_sha256: str
    expected_tier: str
    drag_dest_bbox: BBox | None = None
    drag_dest_center: Point | None = None
    drag_dest_target: GroundingTarget | None = None
    text_to_type: str | None = None
    sensitive_regions: tuple[BBox, ...] = ()
    widget_logical_size: int = 24


def bbox_center(bbox: BBox) -> Point:
    """Return integer center ``(cx, cy)`` of ``(x, y, w, h)``."""
    return (bbox[0] + bbox[2] // 2, bbox[1] + bbox[3] // 2)


def project_logical_to_physical(bbox: BBox, dpi_scale: float) -> BBox:
    """Project a logical UI bbox ``(x, y, w, h)`` into physical pixels for ``dpi_scale``."""
    if dpi_scale <= 0.0:
        raise ValueError(f"dpi_scale must be > 0, got {dpi_scale!r}")
    x, y, w, h = bbox
    px = int(round(x * dpi_scale))
    py = int(round(y * dpi_scale))
    pw = max(1, int(round(w * dpi_scale)))
    ph = max(1, int(round(h * dpi_scale)))
    return (px, py, pw, ph)


def project_physical_to_logical(bbox: BBox, dpi_scale: float) -> BBox:
    """Project a physical pixel bbox ``(x, y, w, h)`` back into logical coordinates."""
    if dpi_scale <= 0.0:
        raise ValueError(f"dpi_scale must be > 0, got {dpi_scale!r}")
    x, y, w, h = bbox
    lx = int(round(x / dpi_scale))
    ly = int(round(y / dpi_scale))
    lw = max(1, int(round(w / dpi_scale)))
    lh = max(1, int(round(h / dpi_scale)))
    return (lx, ly, lw, lh)


def scale_point(point: Point, dpi_scale: float) -> Point:
    """Scale a 2D point by ``dpi_scale``."""
    if dpi_scale <= 0.0:
        raise ValueError(f"dpi_scale must be > 0, got {dpi_scale!r}")
    return (int(round(point[0] * dpi_scale)), int(round(point[1] * dpi_scale)))


def _draw_rect(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    w: int,
    h: int,
    color: RGB,
) -> None:
    x0 = max(0, x)
    y0 = max(0, y)
    x1 = min(width, x + w)
    y1 = min(height, y + h)
    if x0 >= x1 or y0 >= y1:
        return
    stride = width * 3
    row = bytes(color) * (x1 - x0)
    row_len = len(row)
    for py in range(y0, y1):
        start = py * stride + x0 * 3
        buf[start : start + row_len] = row


def _draw_border(
    buf: bytearray,
    width: int,
    height: int,
    bbox: BBox,
    color: RGB,
    thickness: int = 1,
) -> None:
    x, y, w, h = bbox
    t = max(1, thickness)
    _draw_rect(buf, width, height, x, y, w, t, color)
    _draw_rect(buf, width, height, x, y + h - t, w, t, color)
    _draw_rect(buf, width, height, x, y, t, h, color)
    _draw_rect(buf, width, height, x + w - t, y, t, h, color)


def _draw_icon_glyph(
    buf: bytearray,
    width: int,
    height: int,
    bbox: BBox,
    pattern_id: int,
    bg: RGB,
    fg: RGB,
) -> None:
    x, y, w, h = bbox
    size = min(w, h)
    _draw_rect(buf, width, height, x, y, w, h, bg)
    m = max(2, size // 5)
    inner_w = max(2, w - 2 * m)
    inner_h = max(2, h - 2 * m)
    pat = pattern_id % 6
    if pat == 0:
        # Left vertical bar + top-right dot
        _draw_rect(buf, width, height, x + m, y + m, max(2, inner_w // 3), inner_h, fg)
        _draw_rect(
            buf,
            width,
            height,
            x + m + inner_w // 2,
            y + m,
            max(2, inner_w // 3),
            max(2, inner_h // 3),
            fg,
        )
    elif pat == 1:
        # Top bar + bottom-right block
        _draw_rect(buf, width, height, x + m, y + m, inner_w, max(2, inner_h // 3), fg)
        _draw_rect(
            buf,
            width,
            height,
            x + w - m - inner_w // 2,
            y + h - m - inner_h // 2,
            max(2, inner_w // 2),
            max(2, inner_h // 2),
            fg,
        )
    elif pat == 2:
        # Diagonal checkerboard
        hw = max(2, inner_w // 2)
        hh = max(2, inner_h // 2)
        _draw_rect(buf, width, height, x + m, y + m, hw, hh, fg)
        _draw_rect(buf, width, height, x + m + hw, y + m + hh, hw, hh, fg)
    elif pat == 3:
        # Right vertical bar + bottom-left accent
        bar_w = max(2, inner_w // 3)
        _draw_rect(buf, width, height, x + w - m - bar_w, y + m, bar_w, inner_h, fg)
        _draw_rect(
            buf,
            width,
            height,
            x + m,
            y + h - m - max(2, inner_h // 3),
            max(2, inner_w // 3),
            max(2, inner_h // 3),
            fg,
        )
    elif pat == 4:
        # Hollow frame with center cross
        _draw_border(buf, width, height, (x + m, y + m, inner_w, inner_h), fg, max(1, size // 12))
        _draw_rect(buf, width, height, x + w // 2 - 1, y + m, 2, inner_h, fg)
    else:
        # Stacked horizontal bars (menu/list icon)
        bar_h = max(2, inner_h // 5)
        for idx in range(3):
            by = y + m + idx * (bar_h + max(1, inner_h // 8))
            _draw_rect(buf, width, height, x + m, by, inner_w, bar_h, fg)


def _new_canvas(width: int, height: int, bg: RGB = (240, 242, 245)) -> bytearray:
    row = bytes(bg) * width
    return bytearray(row * height)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _nearest_dhash(
    png_bytes: bytes,
    target_bbox: BBox,
) -> int | None:
    """Extract reference 64-bit dHash from the closest detected region to ``target_bbox``."""
    candidates = parse_dense_ui_regions(png_bytes, min_box_px=6, edge_threshold=24)
    if not candidates:
        return None
    cx, cy = bbox_center(target_bbox)
    nearest = min(
        candidates,
        key=lambda c: math.hypot(c.center[0] - cx, c.center[1] - cy),
    )
    return nearest.dhash_64


def _make_task(
    *,
    task_id: str,
    category: str,
    action: str,
    description: str,
    logical_size: tuple[int, int],
    dpi_scale: float,
    target: GroundingTarget,
    ax_nodes: Sequence[AXNode],
    ground_truth_bbox: BBox,
    image_png: bytes,
    expected_tier: str,
    drag_dest_bbox: BBox | None = None,
    drag_dest_target: GroundingTarget | None = None,
    text_to_type: str | None = None,
    sensitive_regions: Sequence[BBox] = (),
    widget_logical_size: int = 24,
) -> ScreenSpotTask:
    phys_w = max(1, int(round(logical_size[0] * dpi_scale)))
    phys_h = max(1, int(round(logical_size[1] * dpi_scale)))
    return ScreenSpotTask(
        task_id=task_id,
        category=category,
        action=action,
        description=description,
        logical_size=logical_size,
        dpi_scale=dpi_scale,
        physical_size=(phys_w, phys_h),
        target=target,
        ax_nodes=tuple(ax_nodes),
        ground_truth_bbox=ground_truth_bbox,
        ground_truth_center=bbox_center(ground_truth_bbox),
        image_png=image_png,
        image_sha256=_sha256_hex(image_png),
        expected_tier=expected_tier,
        drag_dest_bbox=drag_dest_bbox,
        drag_dest_center=bbox_center(drag_dest_bbox) if drag_dest_bbox is not None else None,
        drag_dest_target=drag_dest_target,
        text_to_type=text_to_type,
        sensitive_regions=tuple(sensitive_regions),
        widget_logical_size=widget_logical_size,
    )


def _build_ide_toolbar_tasks(
    logical_size: tuple[int, int],
    dpi_scale: float,
    seed: int,
) -> list[ScreenSpotTask]:
    """Dense IDE toolbar with small (<=24px logical) widgets backed by AXTree."""
    lw, lh = logical_size
    pw = max(1, int(round(lw * dpi_scale)))
    ph = max(1, int(round(lh * dpi_scale)))
    buf = _new_canvas(pw, ph, (238, 240, 244))

    toolbar_h = max(1, int(round(36 * dpi_scale)))
    _draw_rect(buf, pw, ph, 0, 0, pw, toolbar_h, (46, 52, 64))

    palette: list[tuple[str, str, RGB, RGB, int]] = [
        ("Run", "button", (56, 142, 60), (240, 255, 240), 0),
        ("Debug", "button", (198, 72, 48), (255, 244, 240), 1),
        ("Format", "button", (48, 108, 184), (242, 248, 255), 2),
        ("Search", "button", (118, 74, 168), (250, 245, 255), 3),
    ]
    widget_logical = 20
    tasks: list[ScreenSpotTask] = []
    ax_nodes: list[AXNode] = []
    bboxes: list[BBox] = []

    for idx, (label, role, bg, fg, pat) in enumerate(palette):
        lx = 12 + idx * 34
        ly = 8
        pb = project_logical_to_physical((lx, ly, widget_logical, widget_logical), dpi_scale)
        _draw_icon_glyph(buf, pw, ph, pb, pat + (seed % 2), bg, fg)
        bboxes.append(pb)
        ax_nodes.append(
            AXNode(
                node_id=f"ide_{idx}",
                role=role,
                name=label,
                structural_path=f"ide/toolbar/{label.lower()}",
                bbox=pb,
            )
        )

    png = encode_png_rgb(pw, ph, bytes(buf))
    for idx, (label, role, _bg, _fg, _pat) in enumerate(palette[:2]):
        pb = bboxes[idx]
        target = GroundingTarget(
            target_id=f"ide_{label.lower()}_dpi{int(dpi_scale * 100)}",
            role=role,
            name=label,
            structural_path=f"ide/toolbar/{label.lower()}",
            expected_bbox=pb,
            visual_hint=f"IDE toolbar {label} icon",
        )
        tasks.append(
            _make_task(
                task_id=f"ide_toolbar_{label.lower()}_{lw}x{lh}_dpi{int(dpi_scale * 100)}",
                category="ide_toolbar",
                action=ACTION_CLICK,
                description=f"Click dense {widget_logical}px IDE toolbar '{label}' button at {dpi_scale:.1f}x DPI",
                logical_size=logical_size,
                dpi_scale=dpi_scale,
                target=target,
                ax_nodes=ax_nodes,
                ground_truth_bbox=pb,
                image_png=png,
                expected_tier=TIER_0_AXTREE,
                widget_logical_size=widget_logical,
            )
        )
    return tasks


def _build_cad_zero_axtree_tasks(
    logical_size: tuple[int, int],
    dpi_scale: float,
    seed: int,
) -> list[ScreenSpotTask]:
    """Zero-AXTree CAD/canvas tool icons & drag source->dest pairs."""
    lw, lh = logical_size
    pw = max(1, int(round(lw * dpi_scale)))
    ph = max(1, int(round(lh * dpi_scale)))

    # Reference frame defines icon dHashes at nominal positions.
    ref_specs: list[tuple[str, int, int, RGB, RGB, int]] = [
        ("Extrude", 20, 20, (42, 85, 160), (245, 248, 255), 0),
        ("Bevel", 64, 20, (36, 130, 92), (245, 255, 248), 1),
        ("NodeSrc", 108, 20, (168, 66, 52), (255, 245, 242), 2),
        ("NodeDst", 220, 120, (112, 68, 158), (250, 245, 255), 3),
    ]
    icon_logical = 24
    ref_buf = _new_canvas(pw, ph, (242, 244, 248))
    ref_boxes: dict[str, BBox] = {}
    for name, lx, ly, bg, fg, pat in ref_specs:
        pb = project_logical_to_physical((lx, ly, icon_logical, icon_logical), dpi_scale)
        _draw_icon_glyph(ref_buf, pw, ph, pb, pat + (seed % 3), bg, fg)
        ref_boxes[name] = pb
    ref_png = encode_png_rgb(pw, ph, bytes(ref_buf))

    dhashes: dict[str, int | None] = {
        name: _nearest_dhash(ref_png, ref_boxes[name]) for name, *_rest in ref_specs
    }

    # Shifted live canvas simulates zero-AXTree DirectX/OpenGL viewport drift.
    dx, dy = 28, 24
    live_buf = _new_canvas(pw, ph, (242, 244, 248))
    live_boxes: dict[str, BBox] = {}
    for name, lx, ly, bg, fg, pat in ref_specs:
        pb = project_logical_to_physical((lx + dx, ly + dy, icon_logical, icon_logical), dpi_scale)
        _draw_icon_glyph(live_buf, pw, ph, pb, pat + (seed % 3), bg, fg)
        live_boxes[name] = pb
    live_png = encode_png_rgb(pw, ph, bytes(live_buf))

    tasks: list[ScreenSpotTask] = []

    # Click task: shifted zero-AXTree icon resolved by Tier 1 dHash + geometry.
    ext_box = live_boxes["Extrude"]
    ext_center = bbox_center(ext_box)
    tasks.append(
        _make_task(
            task_id=f"cad_zero_ax_extrude_{lw}x{lh}_dpi{int(dpi_scale * 100)}",
            category="zero_axtree",
            action=ACTION_CLICK,
            description=f"Locate shifted zero-AXTree CAD 'Extrude' icon ({icon_logical}px) at {dpi_scale:.1f}x DPI",
            logical_size=logical_size,
            dpi_scale=dpi_scale,
            target=GroundingTarget(
                target_id=f"cad_extrude_dpi{int(dpi_scale * 100)}",
                role="button",
                name="Extrude",
                structural_path="cad/canvas/extrude",
                expected_bbox=ref_boxes["Extrude"],
                expected_dhash=dhashes["Extrude"],
                relative_anchor=(ext_center[0] / pw, ext_center[1] / ph),
                visual_hint="CAD Extrude canvas icon",
            ),
            ax_nodes=(),
            ground_truth_bbox=ext_box,
            image_png=live_png,
            expected_tier=TIER_1_VISUAL_LOCAL,
            widget_logical_size=icon_logical,
        )
    )

    # Drag task: NodeSrc -> NodeDst across zero-AXTree canvas.
    src_box = live_boxes["NodeSrc"]
    dst_box = live_boxes["NodeDst"]
    src_c = bbox_center(src_box)
    dst_c = bbox_center(dst_box)
    src_target = GroundingTarget(
        target_id=f"cad_drag_src_dpi{int(dpi_scale * 100)}",
        role="button",
        name="NodeSrc",
        structural_path="cad/canvas/node_src",
        expected_bbox=ref_boxes["NodeSrc"],
        expected_dhash=dhashes["NodeSrc"],
        relative_anchor=(src_c[0] / pw, src_c[1] / ph),
        visual_hint="CAD drag source node",
    )
    dst_target = GroundingTarget(
        target_id=f"cad_drag_dst_dpi{int(dpi_scale * 100)}",
        role="button",
        name="NodeDst",
        structural_path="cad/canvas/node_dst",
        expected_bbox=ref_boxes["NodeDst"],
        expected_dhash=dhashes["NodeDst"],
        relative_anchor=(dst_c[0] / pw, dst_c[1] / ph),
        visual_hint="CAD drag destination node",
    )
    tasks.append(
        _make_task(
            task_id=f"cad_drag_node_{lw}x{lh}_dpi{int(dpi_scale * 100)}",
            category="cad_canvas",
            action=ACTION_DRAG,
            description=f"Drag zero-AXTree CAD NodeSrc to NodeDst at {dpi_scale:.1f}x DPI",
            logical_size=logical_size,
            dpi_scale=dpi_scale,
            target=src_target,
            drag_dest_target=dst_target,
            drag_dest_bbox=dst_box,
            ax_nodes=(),
            ground_truth_bbox=src_box,
            image_png=live_png,
            expected_tier=TIER_1_VISUAL_LOCAL,
            widget_logical_size=icon_logical,
        )
    )
    return tasks


def _build_spreadsheet_type_task(
    logical_size: tuple[int, int],
    dpi_scale: float,
) -> ScreenSpotTask:
    """Spreadsheet cell targeting (type action) backed by AXTree."""
    lw, lh = logical_size
    pw = max(1, int(round(lw * dpi_scale)))
    ph = max(1, int(round(lh * dpi_scale)))
    buf = _new_canvas(pw, ph, (255, 255, 255))

    cell_w, cell_h = 64, 22
    grid_color: RGB = (206, 212, 220)
    for r in range(5):
        for c in range(4):
            cb = project_logical_to_physical(
                (16 + c * cell_w, 32 + r * cell_h, cell_w, cell_h),
                dpi_scale,
            )
            _draw_border(buf, pw, ph, cb, grid_color, max(1, int(round(dpi_scale))))

    target_cell = project_logical_to_physical((16 + 2 * cell_w, 32 + 1 * cell_h, cell_w, cell_h), dpi_scale)
    _draw_border(buf, pw, ph, target_cell, (34, 118, 220), max(1, int(round(2 * dpi_scale))))
    png = encode_png_rgb(pw, ph, bytes(buf))

    ax_node = AXNode(
        node_id="sheet_c2",
        role="textbox",
        name="Cell C2",
        structural_path="spreadsheet/grid/c2",
        bbox=target_cell,
    )
    target = GroundingTarget(
        target_id=f"sheet_c2_dpi{int(dpi_scale * 100)}",
        role="textbox",
        name="Cell C2",
        structural_path="spreadsheet/grid/c2",
        expected_bbox=target_cell,
        visual_hint="Active spreadsheet cell C2",
    )
    return _make_task(
        task_id=f"spreadsheet_type_c2_{lw}x{lh}_dpi{int(dpi_scale * 100)}",
        category="spreadsheet",
        action=ACTION_TYPE,
        description=f"Focus spreadsheet cell C2 and type formula at {dpi_scale:.1f}x DPI",
        logical_size=logical_size,
        dpi_scale=dpi_scale,
        target=target,
        ax_nodes=(ax_node,),
        ground_truth_bbox=target_cell,
        image_png=png,
        expected_tier=TIER_0_AXTREE,
        text_to_type="=SUM(A2:B2)",
        widget_logical_size=cell_h,
    )


def _build_redacted_dialog_task(
    logical_size: tuple[int, int],
    dpi_scale: float,
) -> ScreenSpotTask:
    """Modal dialog with sensitive password/token region requiring #000000 redaction."""
    lw, lh = logical_size
    pw = max(1, int(round(lw * dpi_scale)))
    ph = max(1, int(round(lh * dpi_scale)))
    buf = _new_canvas(pw, ph, (228, 232, 238))

    dlg = project_logical_to_physical((36, 28, 240, 144), dpi_scale)
    _draw_rect(buf, pw, ph, *dlg, (255, 255, 255))
    _draw_border(buf, pw, ph, dlg, (120, 128, 140), max(1, int(round(dpi_scale))))

    # Bright non-black sensitive field so redaction verification proves pixels change to #000000.
    secret_box = project_logical_to_physical((56, 74, 180, 22), dpi_scale)
    _draw_rect(buf, pw, ph, *secret_box, (255, 210, 120))
    _draw_border(buf, pw, ph, secret_box, (180, 90, 40), max(1, int(round(dpi_scale))))

    # Confirm button in dialog (no AXTree / no dHash -> escalates to Tier 2).
    confirm_box = project_logical_to_physical((190, 132, 68, 24), dpi_scale)
    _draw_rect(buf, pw, ph, *confirm_box, (38, 114, 212))
    _draw_rect(
        buf,
        pw,
        ph,
        confirm_box[0] + max(4, confirm_box[2] // 5),
        confirm_box[1] + max(4, confirm_box[3] // 3),
        max(4, confirm_box[2] * 3 // 5),
        max(2, confirm_box[3] // 3),
        (255, 255, 255),
    )

    png = encode_png_rgb(pw, ph, bytes(buf))
    target = GroundingTarget(
        target_id=f"dlg_confirm_dpi{int(dpi_scale * 100)}",
        role="button",
        name="Confirm",
        structural_path="dialog/footer/confirm",
        expected_bbox=None,
        expected_dhash=None,
        visual_hint="Blue Confirm button in redacted modal dialog",
        sensitive_regions=(secret_box,),
    )
    return _make_task(
        task_id=f"dialog_redacted_confirm_{lw}x{lh}_dpi{int(dpi_scale * 100)}",
        category="redacted_dialog",
        action=ACTION_CLICK,
        description=f"Click Confirm in modal dialog with #000000 redacted secret field at {dpi_scale:.1f}x DPI",
        logical_size=logical_size,
        dpi_scale=dpi_scale,
        target=target,
        ax_nodes=(),
        ground_truth_bbox=confirm_box,
        image_png=png,
        expected_tier=TIER_2_HOSTED_JEV,
        sensitive_regions=(secret_box,),
        widget_logical_size=24,
    )


def build_screenspot_suite(
    *,
    resolution_profile: str = "compact",
    dpi_scales: Sequence[float] = DPI_PRESETS,
    include_redacted: bool = True,
    seed: int = 2086,
) -> list[ScreenSpotTask]:
    """Build a deterministic in-memory ScreenSpot-Pro / OSWorld-style task suite.

    Covers dense IDE toolbars (<=24px logical), zero-AXTree CAD/canvas icons,
    drag source->dest pairs, spreadsheet cell typing, and sensitive-region
    redacted modal dialogs across multiple DPI scales.
    """
    if resolution_profile not in RESOLUTION_PRESETS:
        raise ValueError(
            f"Unknown resolution_profile {resolution_profile!r}; "
            f"expected one of {sorted(RESOLUTION_PRESETS)}"
        )
    logical_size = RESOLUTION_PRESETS[resolution_profile]
    tasks: list[ScreenSpotTask] = []
    for raw_dpi in dpi_scales:
        dpi = float(raw_dpi)
        if dpi <= 0.0:
            raise ValueError(f"dpi_scale must be > 0, got {raw_dpi!r}")
        tasks.extend(_build_ide_toolbar_tasks(logical_size, dpi, seed))
        tasks.extend(_build_cad_zero_axtree_tasks(logical_size, dpi, seed))
        tasks.append(_build_spreadsheet_type_task(logical_size, dpi))
        if include_redacted:
            tasks.append(_build_redacted_dialog_task(logical_size, dpi))
    return tasks
