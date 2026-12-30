"""Linux AT-SPI accessibility extractor cell."""

from __future__ import annotations

import importlib.util
import sys
import time
from typing import Any

from .base import (
    A11yExtractorCell,
    A11yNode,
    A11yTreeSnapshot,
    normalize_a11y_bbox,
    normalize_a11y_role,
)


class LinuxATSPIExtractorCell(A11yExtractorCell):
    """Linux AT-SPI (pyatspi) accessibility extractor cell."""

    platform_key = "linux"
    priority = 10

    def is_available(self) -> bool:
        if not sys.platform.startswith("linux"):
            return False
        return importlib.util.find_spec("pyatspi") is not None

    def guard_atspi_interface(self, interface_name: str, *, target: str = "") -> None:
        self.guard_readonly_operation(interface_name, target=target)

    def extract_tree(
        self,
        *,
        window_handle: Any = None,
        max_depth: int = 6,
        max_nodes: int = 512,
        timeout_ms: float = 120.0,
    ) -> A11yTreeSnapshot:
        t0 = time.perf_counter()
        if not sys.platform.startswith("linux"):
            return A11yTreeSnapshot(
                platform="linux",
                nodes=(),
                backend="linux_atspi",
                complete=False,
                error="platform_unavailable",
                extracted_at_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            )
        if importlib.util.find_spec("pyatspi") is None:
            return A11yTreeSnapshot(
                platform="linux",
                nodes=(),
                backend="linux_atspi",
                complete=False,
                error="pyatspi_unavailable",
                extracted_at_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            )

        import pyatspi  # type: ignore[import-not-found]

        deadline = t0 + max(timeout_ms, 1.0) / 1000.0
        nodes: list[A11yNode] = []
        complete = True
        root_window = ""
        error_msg: str | None = None

        def _walk(obj: Any, path: str, depth: int) -> None:
            nonlocal complete, root_window
            if depth > max_depth or len(nodes) >= max_nodes or time.perf_counter() >= deadline:
                if len(nodes) >= max_nodes or time.perf_counter() >= deadline:
                    complete = False
                return
            try:
                name = str(getattr(obj, "name", "") or "")
                role = str(obj.getRoleName() or "") if hasattr(obj, "getRoleName") else ""
                if not root_window and name:
                    root_window = name
                bbox = (0, 0, 0, 0)
                if hasattr(obj, "queryComponent"):
                    try:
                        comp = obj.queryComponent()
                        ext = comp.getExtents(pyatspi.DESKTOP_COORDS)
                        bbox = (int(ext.x), int(ext.y), int(ext.width), int(ext.height))
                    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                        bbox = (0, 0, 0, 0)
                nodes.append(
                    A11yNode(
                        node_id=f"atspi:{len(nodes)}",
                        role=normalize_a11y_role(role),
                        name=name,
                        bbox=normalize_a11y_bbox(bbox),
                        control_type=role,
                        platform="linux",
                        structural_path=path,
                        enabled=True,
                        visible=True,
                    )
                )
                child_count = int(getattr(obj, "childCount", 0) or 0)
                for idx in range(child_count):
                    if len(nodes) >= max_nodes or time.perf_counter() >= deadline:
                        complete = False
                        break
                    child = obj.getChildAtIndex(idx)
                    if child is not None:
                        _walk(child, f"{path}/{idx}", depth + 1)
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                return

        try:
            self.guard_atspi_interface("atspi_get_desktop")
            desktop = pyatspi.Registry.getDesktop(0)
            _walk(desktop, "desktop", 0)
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
            complete = False
            error_msg = str(exc)

        return A11yTreeSnapshot(
            platform="linux",
            nodes=tuple(nodes),
            root_window=root_window,
            extracted_at_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            backend="linux_atspi",
            complete=complete,
            error=error_msg,
        )


__all__ = ["LinuxATSPIExtractorCell"]
