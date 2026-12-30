from __future__ import annotations

import struct
import sys
import time
import zlib
from typing import Any

import pytest

import fractalpus.ghost_hands as ghost_hands_pkg
from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands import (
    GROUNDING_SOURCE_A11Y,
    GROUNDING_SOURCE_JEV_FUSION,
    A11yExtractorCell,
    A11yNode,
    A11yTreeSnapshot,
    GhostHands,
    GroundingFusionConfig,
    GroundingFusionEngine,
    HybridGroundingReceipt,
    discover_a11y_cells,
    get_active_a11y_cell,
    ground_target_hybrid,
    register_a11y_cell,
)
from fractalpus.ghost_hands.a11y_cells import (
    atspi_linux,
    ax_macos,
    score_a11y_node,
)
from fractalpus.ghost_hands.grounding_cascade import TieredGroundingCascade


def _minimal_png_bytes() -> bytes:
    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\xff\xff")
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    idx = int(0.95 * (len(ordered) - 1))
    return ordered[idx]


def _build_realistic_snapshot(node_count: int = 150) -> tuple[A11yTreeSnapshot, list[tuple[str, str]]]:
    """Build a nested desktop UI tree with varied controls and deterministic queries."""
    roles = [
        ("toolbar", "Main Toolbar", "toolbar"),
        ("dialog", "Settings Dialog", "window"),
        ("form", "Profile Form", "pane"),
        ("list", "Recent Items", "list"),
        ("button", "Action Button", "button"),
        ("textbox", "Input Field", "edit"),
        ("combobox", "Selector", "combobox"),
        ("tab", "Workspace Tab", "tabitem"),
    ]
    nodes: list[A11yNode] = []
    queries: list[tuple[str, str]] = []

    for i in range(node_count):
        role, base_name, control_type = roles[i % len(roles)]
        section = f"Section{i // 20}"
        name = f"{base_name} {i:03d}"
        automation_id = f"auto_{role}_{i:03d}"
        x = 20 + (i % 10) * 110
        y = 40 + ((i // 10) % 15) * 38
        nodes.append(
            A11yNode(
                node_id=f"node_{i:03d}",
                role=role,
                name=name,
                bbox=(x, y, 96, 30),
                states=("visible", "enabled"),
                control_type=control_type,
                platform=sys.platform,
                automation_id=automation_id,
                structural_path=f"root/{section}/{role}/{automation_id}",
                enabled=True,
                visible=True,
            )
        )
        if len(queries) < 60:
            # Mix exact names, role-qualified names, automation IDs, and partial tokens
            if i % 4 == 0:
                queries.append((name, role))
            elif i % 4 == 1:
                queries.append((automation_id, ""))
            elif i % 4 == 2:
                queries.append((f"{base_name} {i:03d}", ""))
            else:
                queries.append((f"{i:03d}", role))

    snapshot = A11yTreeSnapshot(
        platform=sys.platform,
        nodes=tuple(nodes),
        root_window="Fractalpus Desktop Benchmark",
        extracted_at_ms=time.perf_counter() * 1000.0,
        backend="synthetic_benchmark",
        complete=True,
    )
    return snapshot, queries


class _TempDropInCell(A11yExtractorCell):
    platform_key = "test_dropin_os"
    priority = 100

    def is_available(self) -> bool:
        return True

    def extract_tree(
        self,
        *,
        window_handle: Any = None,
        max_depth: int = 6,
        max_nodes: int = 512,
        timeout_ms: float = 120.0,
    ) -> A11yTreeSnapshot:
        return A11yTreeSnapshot(
            platform=self.platform_key,
            nodes=(
                A11yNode(
                    node_id="dropin-1",
                    role="button",
                    name="DropIn OK",
                    bbox=(10, 20, 80, 30),
                    platform=self.platform_key,
                ),
            ),
            backend="temp_dropin",
            complete=True,
        )


def _fake_vision_handler(
    target: Any,
    image_bytes: bytes | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return {
        "hit": True,
        "confidence": 0.93,
        "bbox": (120, 240, 140, 44),
        "center": (190, 262),
        "model_id": HOSTED_JEV_MODEL_ID,
        "jev_call_id": "jev-test-call-001",
        "cost_usd_est": 0.0012,
    }


# ---------------------------------------------------------------------------
# 1. Drop-in cell auto-discovery tests
# ---------------------------------------------------------------------------


def test_discover_a11y_cells_finds_all_platform_modules() -> None:
    cells = discover_a11y_cells(force_refresh=True)
    keys = {c.platform_key for c in cells}
    assert "win32" in keys
    assert "darwin" in keys
    assert "linux" in keys


def test_register_custom_dropin_cell_and_cleanup() -> None:
    cell = _TempDropInCell()
    register_a11y_cell(cell)
    try:
        active = get_active_a11y_cell(platform_key="test_dropin_os")
        assert active is cell
        snap = active.extract_tree()
        assert snap.platform == "test_dropin_os"
        assert snap.complete is True
        assert len(snap.nodes) == 1
        assert snap.nodes[0].name == "DropIn OK"
    finally:
        # Refresh registry to remove the temporary cell
        discover_a11y_cells(force_refresh=True)
        restored = get_active_a11y_cell(platform_key="test_dropin_os")
        assert restored is None or restored.platform_key != "test_dropin_os"


@pytest.mark.skipif(sys.platform != "win32", reason="Non-host guard check runs on Windows host")
def test_non_host_cells_return_unavailable_snapshot_on_windows() -> None:
    mac_cell = ax_macos.MacOSAXExtractorCell()
    assert mac_cell.is_available() is False
    mac_snap = mac_cell.extract_tree(max_nodes=32, timeout_ms=50.0)
    assert mac_snap.complete is False
    assert mac_snap.error == "platform_unavailable"
    assert mac_snap.platform == "darwin"

    linux_cell = atspi_linux.LinuxATSPIExtractorCell()
    assert linux_cell.is_available() is False
    linux_snap = linux_cell.extract_tree(max_nodes=32, timeout_ms=50.0)
    assert linux_snap.complete is False
    assert linux_snap.error == "platform_unavailable"
    assert linux_snap.platform == "linux"


# ---------------------------------------------------------------------------
# 2. Real latency benchmark (<150ms p95)
# ---------------------------------------------------------------------------


def test_a11y_grounding_150_nodes_60_queries_p95_under_150ms() -> None:
    snapshot, queries = _build_realistic_snapshot(150)
    assert len(snapshot.nodes) == 150
    assert len(queries) == 60

    engine = GroundingFusionEngine()
    latencies_ms: list[float] = []
    hits = 0

    for query, role in queries:
        t0 = time.perf_counter()
        receipt = engine.ground(query, role=role, snapshot=snapshot)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(elapsed_ms)

        if receipt.hit:
            hits += 1
        assert receipt.grounding_source == GROUNDING_SOURCE_A11Y
        assert receipt.escalated is False
        assert receipt.hosted_jev_api is False
        assert receipt.bbox is not None
        assert receipt.bbox[2] > 0 and receipt.bbox[3] > 0
        assert receipt.center is not None

    assert hits == len(queries)
    p95_ms = _p95(latencies_ms)
    assert p95_ms < 150.0, f"Expected p95 < 150ms, got {p95_ms:.2f}ms"


# ---------------------------------------------------------------------------
# 3. Live Windows UIA extraction smoke test
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="Windows UIA live test requires win32")
def test_live_windows_uia_extraction_latency_under_150ms() -> None:
    cell = get_active_a11y_cell()
    assert cell is not None
    assert cell.platform_key == "win32"

    latencies_ms: list[float] = []
    for _ in range(10):
        t0 = time.perf_counter()
        snapshot = cell.extract_tree(max_nodes=256, timeout_ms=120.0)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(elapsed_ms)

        assert snapshot.platform == "win32"
        assert snapshot.backend in {"win32_uia", "win32_ctypes"}
        assert isinstance(snapshot.nodes, tuple)

    p95_ms = _p95(latencies_ms)
    assert p95_ms < 150.0, f"Live Windows UIA p95 extraction {p95_ms:.2f}ms exceeded 150ms"


# ---------------------------------------------------------------------------
# 4. Seamless hosted jev-1.16.0 Vision escalation tests
# ---------------------------------------------------------------------------


def test_canvas_or_custom_control_escalates_to_hosted_jev() -> None:
    snapshot = A11yTreeSnapshot(
        platform=sys.platform,
        nodes=(
            A11yNode(
                node_id="c1",
                role="canvas",
                name="Design Viewport",
                bbox=(0, 0, 800, 600),
                control_type="custom",
            ),
        ),
        backend="test",
    )
    engine = GroundingFusionEngine(vision_handler=_fake_vision_handler)
    receipt = engine.ground("Design Viewport", snapshot=snapshot, image_bytes=_minimal_png_bytes())

    assert receipt.grounding_source == GROUNDING_SOURCE_JEV_FUSION
    assert receipt.escalated is True
    assert receipt.escalation_reason == "canvas_or_custom_control"
    assert receipt.hosted_jev_api is True
    assert receipt.model_id == HOSTED_JEV_MODEL_ID
    assert receipt.jev_call_id
    assert receipt.hit is True
    assert receipt.bbox == (120, 240, 140, 44)
    assert receipt.center == (190, 262)


def test_missing_target_escalates_to_hosted_jev() -> None:
    snapshot, _ = _build_realistic_snapshot(10)
    engine = GroundingFusionEngine(vision_handler=_fake_vision_handler)
    receipt = engine.ground("NonExistentQuantumButtonXYZ", snapshot=snapshot, image_bytes=_minimal_png_bytes())

    assert receipt.grounding_source == GROUNDING_SOURCE_JEV_FUSION
    assert receipt.escalated is True
    assert receipt.hosted_jev_api is True
    assert receipt.model_id == HOSTED_JEV_MODEL_ID
    assert receipt.hit is True


def test_ambiguous_multi_match_escalates_to_hosted_jev() -> None:
    snapshot = A11yTreeSnapshot(
        platform=sys.platform,
        nodes=(
            A11yNode(node_id="b1", role="button", name="Submit", bbox=(10, 10, 90, 30)),
            A11yNode(node_id="b2", role="button", name="Submit", bbox=(120, 10, 90, 30)),
        ),
        backend="test",
    )
    engine = GroundingFusionEngine(vision_handler=_fake_vision_handler)
    receipt = engine.ground("Submit", role="button", snapshot=snapshot, image_bytes=_minimal_png_bytes())

    assert receipt.grounding_source == GROUNDING_SOURCE_JEV_FUSION
    assert receipt.escalated is True
    assert receipt.escalation_reason == "ambiguous_multi_match"
    assert receipt.hosted_jev_api is True
    assert receipt.model_id == HOSTED_JEV_MODEL_ID


def test_low_confidence_match_escalates_cleanly() -> None:
    snapshot = A11yTreeSnapshot(
        platform=sys.platform,
        nodes=(
            A11yNode(node_id="b1", role="button", name="Save Draft Now", bbox=(10, 10, 90, 30)),
        ),
        backend="test",
    )
    cfg = GroundingFusionConfig(confidence_threshold=0.99)
    engine = GroundingFusionEngine(vision_handler=_fake_vision_handler, config=cfg)
    receipt = engine.ground("Save", snapshot=snapshot, image_bytes=_minimal_png_bytes())

    assert receipt.grounding_source == GROUNDING_SOURCE_JEV_FUSION
    assert receipt.escalated is True
    assert receipt.escalation_reason == "a11y_low_confidence"
    assert receipt.hosted_jev_api is True


def test_disabled_and_invisible_nodes_are_skipped_by_score() -> None:
    disabled = A11yNode(
        node_id="d1",
        role="button",
        name="Confirm",
        bbox=(10, 10, 80, 30),
        enabled=False,
        visible=True,
    )
    invisible = A11yNode(
        node_id="i1",
        role="button",
        name="Confirm",
        bbox=(10, 10, 80, 30),
        enabled=True,
        visible=False,
    )
    assert score_a11y_node(disabled, "Confirm", role="button") == 0.0
    assert score_a11y_node(invisible, "Confirm", role="button") == 0.0


def test_hybrid_grounding_receipt_round_trip() -> None:
    original = HybridGroundingReceipt(
        grounding_source=GROUNDING_SOURCE_JEV_FUSION,
        latency_ms=18.4,
        confidence=0.91,
        bbox=(50, 60, 120, 40),
        center=(110, 80),
        target_query="Checkout",
        platform="win32",
        matched_role="button",
        matched_name="Checkout",
        escalated=True,
        escalation_reason="canvas_or_custom_control",
        hosted_jev_api=True,
        model_id=HOSTED_JEV_MODEL_ID,
        jev_call_id="jev-rt-42",
        cost_usd_est=0.0021,
        candidate_count=3,
        hit=True,
    )
    payload = original.to_dict()
    restored = HybridGroundingReceipt.from_dict(payload)
    assert restored == original


# ---------------------------------------------------------------------------
# 5. Pipeline integration tests
# ---------------------------------------------------------------------------


def test_tiered_grounding_cascade_ground_hybrid() -> None:
    snapshot = A11yTreeSnapshot(
        platform=sys.platform,
        nodes=(
            A11yNode(node_id="ok-1", role="button", name="Apply Changes", bbox=(20, 30, 100, 32)),
            A11yNode(node_id="cv-1", role="canvas", name="Chart Canvas", bbox=(0, 80, 600, 300)),
        ),
        backend="test",
    )
    cascade = TieredGroundingCascade(vision_handler=_fake_vision_handler)

    hit_receipt = cascade.ground_hybrid("Apply Changes", role="button", snapshot=snapshot)
    assert isinstance(hit_receipt, HybridGroundingReceipt)
    assert hit_receipt.grounding_source == GROUNDING_SOURCE_A11Y
    assert hit_receipt.hit is True
    assert hit_receipt.escalated is False

    esc_receipt = cascade.ground_hybrid("Chart Canvas", snapshot=snapshot, image_bytes=_minimal_png_bytes())
    assert isinstance(esc_receipt, HybridGroundingReceipt)
    assert esc_receipt.grounding_source == GROUNDING_SOURCE_JEV_FUSION
    assert esc_receipt.escalated is True
    assert esc_receipt.hosted_jev_api is True


def test_ghost_hands_ground_target_hybrid_and_last_receipt() -> None:
    snapshot = A11yTreeSnapshot(
        platform=sys.platform,
        nodes=(
            A11yNode(node_id="btn-1", role="button", name="Export CSV", bbox=(15, 25, 110, 30)),
        ),
        backend="test",
    )
    gh = GhostHands()
    result = gh.ground_target_hybrid("Export CSV", role="button", snapshot=snapshot)
    assert isinstance(result, dict)
    assert result["grounding_source"] == GROUNDING_SOURCE_A11Y
    assert isinstance(result["latency_ms"], (int, float))
    assert result["confidence"] > 0.0
    assert result["bbox"] == [15, 25, 110, 30] or result["bbox"] == (15, 25, 110, 30)
    assert gh._last_grounding_receipt == result


def test_ground_target_hybrid_helper_and_public_exports() -> None:
    snapshot = A11yTreeSnapshot(
        platform=sys.platform,
        nodes=(
            A11yNode(node_id="n1", role="textbox", name="Search", bbox=(40, 10, 200, 28)),
        ),
        backend="test",
    )
    receipt = ground_target_hybrid("Search", role="textbox", snapshot=snapshot)
    assert isinstance(receipt, HybridGroundingReceipt)
    assert receipt.hit is True
    assert receipt.grounding_source == GROUNDING_SOURCE_A11Y

    for name in (
        "A11yNode",
        "A11yTreeSnapshot",
        "A11yExtractorCell",
        "discover_a11y_cells",
        "get_active_a11y_cell",
        "register_a11y_cell",
        "GROUNDING_SOURCE_A11Y",
        "GROUNDING_SOURCE_JEV_FUSION",
        "GroundingFusionConfig",
        "GroundingFusionEngine",
        "HybridGroundingReceipt",
        "ground_target_hybrid",
    ):
        assert hasattr(ghost_hands_pkg, name), f"Missing export: {name}"


def test_escalation_without_image_or_handler_returns_structured_receipt() -> None:
    snapshot = A11yTreeSnapshot(platform=sys.platform, nodes=(), backend="test")
    engine = GroundingFusionEngine(vision_handler=None)
    receipt = engine.ground("Missing Target", snapshot=snapshot, image_bytes=None)

    assert receipt.hit is False
    assert receipt.escalated is True
    assert receipt.hosted_jev_api is True
    assert receipt.grounding_source == GROUNDING_SOURCE_JEV_FUSION
    assert receipt.model_id == HOSTED_JEV_MODEL_ID
