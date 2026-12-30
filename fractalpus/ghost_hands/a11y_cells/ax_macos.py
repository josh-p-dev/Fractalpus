"""macOS Accessibility (AX) extractor cell."""

from __future__ import annotations

import subprocess
import sys
import time
from typing import Any

from .base import A11yExtractorCell, A11yNode, A11yTreeSnapshot


class MacOSAXExtractorCell(A11yExtractorCell):
    """macOS ApplicationServices / osascript accessibility extractor cell."""

    platform_key = "darwin"
    priority = 10

    def is_available(self) -> bool:
        return sys.platform == "darwin"

    def extract_tree(
        self,
        *,
        window_handle: Any = None,
        max_depth: int = 6,
        max_nodes: int = 512,
        timeout_ms: float = 120.0,
    ) -> A11yTreeSnapshot:
        t0 = time.perf_counter()
        if sys.platform != "darwin":
            return A11yTreeSnapshot(
                platform="darwin",
                nodes=(),
                backend="macos_ax",
                complete=False,
                error="platform_unavailable",
                extracted_at_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            )

        timeout_s = max(timeout_ms / 1000.0, 0.05)
        nodes: list[A11yNode] = []
        root_window = ""
        complete = True
        error_msg: str | None = None

        script = (
            'tell application "System Events"\n'
            '  set frontApp to first application process whose frontmost is true\n'
            '  set winName to name of frontApp\n'
            '  return winName\n'
            'end tell'
        )
        try:
            proc = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            if proc.returncode == 0:
                root_window = proc.stdout.strip()
                if root_window and len(nodes) < max_nodes:
                    nodes.append(
                        A11yNode(
                            node_id="ax:root",
                            role="window",
                            name=root_window,
                            bbox=(0, 0, 1, 1),
                            states=("visible", "enabled"),
                            control_type="AXWindow",
                            platform="darwin",
                            structural_path="root",
                            enabled=True,
                            visible=True,
                        )
                    )
            else:
                complete = False
                error_msg = proc.stderr.strip() or f"osascript_exit_{proc.returncode}"
        except subprocess.TimeoutExpired:
            complete = False
            error_msg = "timeout"
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            complete = False
            error_msg = str(exc)

        return A11yTreeSnapshot(
            platform="darwin",
            nodes=tuple(nodes),
            root_window=root_window,
            extracted_at_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            backend="macos_ax",
            complete=complete,
            error=error_msg,
        )


__all__ = ["MacOSAXExtractorCell"]
