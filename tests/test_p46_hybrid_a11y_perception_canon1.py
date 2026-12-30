"""Behavioral tests for P46 hybrid accessibility perception & Canon Law 1 guards."""

from __future__ import annotations

import sys

import pytest

from fractalpus.ghost_hands.a11y_cells import (
    A11yExtractorCell,
    A11yNode,
    A11yTreeSnapshot,
    LinuxATSPIExtractorCell,
    WindowsUIAExtractorCell,
    discover_a11y_cells,
    get_active_a11y_cell,
    score_a11y_node,
)
from fractalpus.ghost_hands.a11y_cells.base import (
    CanonLaw1MutationViolation,
    assert_canon_law_1_readonly,
    normalize_a11y_bbox,
    normalize_a11y_role,
)


def _sample_snapshot(platform: str = "win32") -> A11yTreeSnapshot:
    return A11yTreeSnapshot(
        platform=platform,
        root_window="MainWindow",
        backend="synthetic",
        nodes=(
            A11yNode(
                node_id="n-btn-1",
                role="push button" if platform == "linux" else "AXButton",
                name="Save Draft",
                bbox=(10, 20, 120, 40),
                platform=platform,
                automation_id="btn_save",
                enabled=True,
                visible=True,
            ),
            A11yNode(
                node_id="n-txt-1",
                role="edit",
                name="Title Input",
                bbox=(10, 80, 200, 30),
                platform=platform,
                enabled=True,
                visible=True,
            ),
            A11yNode(
                node_id="n-canvas-1",
                role="canvas",
                name="Viewport",
                bbox=(0, 120, 800, 600),
                platform=platform,
                enabled=True,
                visible=True,
            ),
            A11yNode(
                node_id="n-disabled",
                role="button",
                name="Save Draft Disabled",
                bbox=(10, 200, 100, 30),
                platform=platform,
                enabled=False,
                visible=True,
            ),
            A11yNode(
                node_id="n-hidden",
                role="button",
                name="Save Draft Hidden",
                bbox=(10, 240, 100, 30),
                platform=platform,
                enabled=True,
                visible=False,
            ),
            A11yNode(
                node_id="n-zero",
                role="button",
                name="Save Draft Zero",
                bbox=(10, 280, -5, 0),
                platform=platform,
                enabled=True,
                visible=True,
            ),
        ),
    )


class TestLiveEntrypoints:
    def test_discover_and_get_active_cell(self) -> None:
        cells = discover_a11y_cells()
        assert len(cells) >= 2
        cell_types = {type(c) for c in cells}
        assert WindowsUIAExtractorCell in cell_types
        assert LinuxATSPIExtractorCell in cell_types
        for cell in cells:
            assert isinstance(cell, A11yExtractorCell)
            assert cell.read_only is True

        active = get_active_a11y_cell()
        assert active is None or isinstance(active, A11yExtractorCell)

    def test_score_a11y_node_behavior(self) -> None:
        btn = A11yNode(
            node_id="b1",
            role="button",
            name="Submit Order",
            bbox=(100, 200, 80, 40),
            automation_id="submit_btn",
        )
        assert score_a11y_node(btn, "Submit Order", role="button") == pytest.approx(1.0)
        assert score_a11y_node(btn, "submit", role="button") > 0.5
        assert score_a11y_node(btn, "", role="") == 0.0

        disabled = A11yNode(
            node_id="b2",
            role="button",
            name="Submit Order",
            bbox=(100, 200, 80, 40),
            enabled=False,
        )
        assert score_a11y_node(disabled, "Submit Order") == 0.0

        invisible = A11yNode(
            node_id="b3",
            role="button",
            name="Submit Order",
            bbox=(100, 200, 80, 40),
            visible=False,
        )
        assert score_a11y_node(invisible, "Submit Order") == 0.0

        zero_box = A11yNode(
            node_id="b4",
            role="button",
            name="Submit Order",
            bbox=(100, 200, 0, 40),
        )
        assert score_a11y_node(zero_box, "Submit Order") == 0.0


class TestCanonLaw1MutationGuards:
    @pytest.mark.parametrize(
        "op",
        [
            "WM_SETTEXT",
            "InvokePattern",
            "ValuePattern.SetValue",
            "SendMessageW",
            "PostMessageW",
        ],
    )
    def test_windows_mutation_ops_blocked(self, op: str) -> None:
        assert issubclass(CanonLaw1MutationViolation, PermissionError)
        with pytest.raises(CanonLaw1MutationViolation, match="Canon Law 1"):
            assert_canon_law_1_readonly(op, platform="win32")
        with pytest.raises(CanonLaw1MutationViolation, match="Canon Law 1"):
            WindowsUIAExtractorCell().guard_win32_api(op)

    @pytest.mark.parametrize(
        "op",
        [
            "do_action",
            "queryAction",
            "queryEditableText",
            "set_text",
        ],
    )
    def test_linux_mutation_ops_blocked(self, op: str) -> None:
        with pytest.raises(CanonLaw1MutationViolation, match="Canon Law 1"):
            assert_canon_law_1_readonly(op, platform="linux")
        with pytest.raises(CanonLaw1MutationViolation, match="Canon Law 1"):
            LinuxATSPIExtractorCell().guard_atspi_interface(op)

    @pytest.mark.parametrize(
        "op",
        [
            "AXPress",
            "AXSetValue",
            "AXUIElementPerformAction",
        ],
    )
    def test_macos_mutation_ops_blocked(self, op: str) -> None:
        with pytest.raises(CanonLaw1MutationViolation, match="Canon Law 1"):
            assert_canon_law_1_readonly(op, platform="darwin")

    @pytest.mark.parametrize("cell_cls", [WindowsUIAExtractorCell, LinuxATSPIExtractorCell])
    def test_cell_mutation_methods_always_blocked(
        self,
        cell_cls: type[A11yExtractorCell],
    ) -> None:
        cell = cell_cls()
        with pytest.raises(CanonLaw1MutationViolation):
            cell.perform_action("click", target="btn")
        with pytest.raises(CanonLaw1MutationViolation):
            cell.invoke(target="btn")
        with pytest.raises(CanonLaw1MutationViolation):
            cell.set_value("hello", target="input")

    def test_readonly_operations_permitted(self) -> None:
        win_cell = WindowsUIAExtractorCell()
        linux_cell = LinuxATSPIExtractorCell()

        assert_canon_law_1_readonly("GetForegroundWindow", platform="win32")
        assert_canon_law_1_readonly("EnumChildWindows", platform="win32")
        assert_canon_law_1_readonly("atspi_get_desktop", platform="linux")
        assert_canon_law_1_readonly("extract_normalized_bounds")

        win_cell.guard_win32_api("GetForegroundWindow")
        win_cell.guard_win32_api("EnumChildWindows")
        linux_cell.guard_atspi_interface("atspi_get_desktop")

        bounds = win_cell.extract_normalized_bounds(snapshot=_sample_snapshot("win32"))
        assert len(bounds) >= 1


class TestNormalizationAndExtractedBounds:
    @pytest.mark.parametrize(
        ("raw_role", "expected"),
        [
            ("button", "button"),
            ("edit", "textbox"),
            ("static", "text"),
            ("push button", "button"),
            ("entry", "textbox"),
            ("check box", "checkbox"),
            ("combo box", "combobox"),
            ("menu item", "menuitem"),
            ("page tab", "tab"),
            ("tool bar", "toolbar"),
            ("scroll bar", "scrollbar"),
            ("progress bar", "progressbar"),
            ("status bar", "status"),
            ("label", "text"),
            ("AXButton", "button"),
            ("AXTextField", "textbox"),
            ("AXStaticText", "text"),
            ("AXCheckBox", "checkbox"),
            ("AXMenuItem", "menuitem"),
            ("AXWindow", "window"),
            ("AXPopUpButton", "combobox"),
            ("AXComboBox", "combobox"),
            ("AXToolbar", "toolbar"),
            ("AXSlider", "slider"),
            ("AXScrollBar", "scrollbar"),
        ],
    )
    def test_normalize_a11y_role(self, raw_role: str, expected: str) -> None:
        assert normalize_a11y_role(raw_role) == expected

    def test_normalize_a11y_bbox(self) -> None:
        assert normalize_a11y_bbox((10.9, 20.1, -15, -3)) == (10, 20, 0, 0)
        assert normalize_a11y_bbox([5, 6, 100, 200]) == (5, 6, 100, 200)

    def test_extract_normalized_bounds_without_query(self) -> None:
        cell = WindowsUIAExtractorCell()
        snap = _sample_snapshot("win32")
        results = cell.extract_normalized_bounds(snapshot=snap, limit=10)

        # Disabled, hidden, and zero-area nodes should be excluded.
        node_ids = {item["node_id"] for item in results}
        assert "n-btn-1" in node_ids
        assert "n-txt-1" in node_ids
        assert "n-canvas-1" in node_ids
        assert "n-disabled" not in node_ids
        assert "n-hidden" not in node_ids
        assert "n-zero" not in node_ids

        expected_keys = {
            "node_id",
            "role",
            "name",
            "bbox",
            "center",
            "score",
            "platform",
            "is_canvas_like",
            "read_only",
        }
        for item in results:
            assert expected_keys.issubset(item.keys())
            assert item["read_only"] is True
            assert item["score"] == pytest.approx(1.0)
            assert isinstance(item["bbox"], list) and len(item["bbox"]) == 4
            assert isinstance(item["center"], list) and len(item["center"]) == 2
            assert all(isinstance(v, int) for v in item["bbox"])
            assert all(isinstance(v, int) for v in item["center"])

        by_id = {item["node_id"]: item for item in results}
        assert by_id["n-btn-1"]["role"] == "button"
        assert by_id["n-txt-1"]["role"] == "textbox"
        assert by_id["n-canvas-1"]["is_canvas_like"] is True
        assert by_id["n-btn-1"]["center"] == [70, 40]

    def test_extract_normalized_bounds_with_query_and_role(self) -> None:
        cell = LinuxATSPIExtractorCell()
        snap = _sample_snapshot("linux")
        results = cell.extract_normalized_bounds(
            "Save Draft",
            role="push button",
            snapshot=snap,
            min_score=0.35,
            limit=5,
        )
        assert len(results) >= 1
        top = results[0]
        assert top["node_id"] == "n-btn-1"
        assert top["role"] == "button"
        assert top["read_only"] is True
        assert top["platform"] == "linux"
        assert top["score"] > 0.5


class TestGracefulFallback:
    def test_windows_extract_tree_non_win32_fallback(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(sys, "platform", "linux")
        cell = WindowsUIAExtractorCell()
        assert cell.is_available() is False
        snap = cell.extract_tree()
        assert isinstance(snap, A11yTreeSnapshot)
        assert snap.nodes == ()
        assert snap.complete is False

    def test_linux_extract_tree_non_linux_fallback(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(sys, "platform", "win32")
        cell = LinuxATSPIExtractorCell()
        assert cell.is_available() is False
        snap = cell.extract_tree()
        assert isinstance(snap, A11yTreeSnapshot)
        assert snap.nodes == ()
        assert snap.complete is False

    def test_linux_extract_tree_missing_pyatspi_fallback(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setitem(sys.modules, "pyatspi", None)
        cell = LinuxATSPIExtractorCell()
        snap = cell.extract_tree()
        assert isinstance(snap, A11yTreeSnapshot)
        assert snap.nodes == ()
        assert snap.complete is False
