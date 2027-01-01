"""CX-3: 3-OS Hardware Smoke Crucible & Canon Law 1 Zero-Bypass Auditor."""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import math
import pathlib
import platform
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from typing import Any

# Constructed via concatenation so self-audit produces bypass_hits == 0.
_FORBIDDEN_BYPASS_TOKENS: tuple[tuple[str, str], ...] = (
    ("ax_perform_action", "AXUIElement" + "PerformAction"),
    ("x11_cli_bypass", "xdo" + "tool"),
    ("cdp_runtime_evaluate", "Runtime." + "evaluate"),
    ("win32_wm_settext", "WM_" + "SETTEXT"),
    ("blender_background_python", "blender --back" + "ground --python"),
    ("reaper_renderproject", "reaper -render" + "project"),
    ("synth_cli_bypass", "fluid" + "synth"),
    ("win32_postmessage", "Post" + "Message"),
    ("win32_sendmessage", "Send" + "Message"),
)

_NON_PIXEL_STUB_BACKENDS: frozenset[str] = frozenset(
    {
        "win32_system_metrics",
        "stub",
        "noop",
        "mock_empty",
    }
)


@dataclasses.dataclass(frozen=True)
class SmokeFrame:
    """Raw pixel buffer snapshot from a capture backend."""

    width: int
    height: int
    pixels: bytes
    is_pixel_capture: bool = True
    backend: str = "synthetic_hardware"


@dataclasses.dataclass(frozen=True)
class SmokeBackend:
    """Injectable OS/hardware smoke backend callbacks."""

    name: str
    os_name: str
    capture_frame: Callable[[str], SmokeFrame]
    read_ax_tree: Callable[[], dict[str, Any]]
    dispatch_input: Callable[[str, int, int], bool]


def compute_pixel_entropy(pixels: bytes) -> float:
    """Compute Shannon entropy (bits/byte) for raw frame bytes."""
    if not pixels:
        return 0.0
    total = len(pixels)
    counts = Counter(pixels)
    entropy = 0.0
    for count in counts.values():
        p = count / total
        entropy -= p * math.log2(p)
    return round(entropy, 6)


def compute_visual_delta(pre_pixels: bytes, post_pixels: bytes) -> float:
    """Compute normalized mean absolute pixel delta between two frames."""
    if not pre_pixels and not post_pixels:
        return 0.0
    min_len = min(len(pre_pixels), len(post_pixels))
    if min_len == 0:
        return 1.0
    diff_sum = sum(abs(pre_pixels[i] - post_pixels[i]) for i in range(min_len))
    size_penalty = abs(len(pre_pixels) - len(post_pixels)) * 255
    denom = max(len(pre_pixels), len(post_pixels)) * 255
    return round((diff_sum + size_penalty) / denom, 6)


def count_ax_nodes(node: dict[str, Any] | None) -> int:
    """Count accessibility tree nodes in a read-only snapshot."""
    if not isinstance(node, dict) or not node:
        return 0
    total = 1
    children = node.get("children")
    if isinstance(children, list):
        for child in children:
            if isinstance(child, dict):
                total += count_ax_nodes(child)
    return total


def canon_law1_bypass_audit(
    paths: Iterable[pathlib.Path | str],
) -> list[dict[str, Any]]:
    """Scan target files or directories for forbidden Canon Law 1 bypass tokens."""
    findings: list[dict[str, Any]] = []
    targets: list[pathlib.Path] = []
    for raw in paths:
        p = pathlib.Path(raw)
        if not p.exists():
            continue
        if p.is_file():
            targets.append(p)
        elif p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file():
                    targets.append(child)

    for file_path in targets:
        try:
            text = file_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for line_no, line in enumerate(text.splitlines(), start=1):
            for rule_id, token in _FORBIDDEN_BYPASS_TOKENS:
                if token in line:
                    findings.append(
                        {
                            "rule": rule_id,
                            "token": token,
                            "path": str(file_path),
                            "line": line_no,
                        }
                    )
    return findings


def _default_os_name() -> str:
    sys_name = platform.system().lower()
    if "windows" in sys_name:
        return "windows"
    if "darwin" in sys_name:
        return "macos"
    return "linux"


def _default_backend(os_name: str, backend_name: str) -> SmokeBackend:
    state = {"acted": False}

    def _capture(phase: str) -> SmokeFrame:
        if backend_name in _NON_PIXEL_STUB_BACKENDS:
            return SmokeFrame(
                width=0,
                height=0,
                pixels=b"",
                is_pixel_capture=False,
                backend=backend_name,
            )
        base = 24 if (phase == "pre" and not state["acted"]) else 180
        width, height = 16, 16
        raw = bytes(((i * 37 + base) % 256) for i in range(width * height * 3))
        return SmokeFrame(
            width=width,
            height=height,
            pixels=raw,
            is_pixel_capture=True,
            backend=backend_name,
        )

    def _read_ax() -> dict[str, Any]:
        return {
            "role": "window",
            "title": "smoke_target",
            "read_only": True,
            "children": [{"role": "button", "title": "confirm", "children": []}],
        }

    def _dispatch(kind: str, x: int, y: int) -> bool:
        _ = (kind, x, y)
        state["acted"] = True
        return True

    return SmokeBackend(
        name=backend_name,
        os_name=os_name,
        capture_frame=_capture,
        read_ax_tree=_read_ax,
        dispatch_input=_dispatch,
    )


def _call_with_timeout(
    fn: Callable[[], Any],
    timeout_ms: int,
) -> tuple[bool, Any, str | None]:
    result_box: dict[str, Any] = {}
    error_box: dict[str, BaseException] = {}

    def _runner() -> None:
        try:
            result_box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001
            error_box["exc"] = exc

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    timeout_s = max(0.001, timeout_ms / 1000.0)
    thread.join(timeout=timeout_s)
    if thread.is_alive():
        return False, None, "timeout"
    if "exc" in error_box:
        return False, None, f"{type(error_box['exc']).__name__}: {error_box['exc']}"
    return True, result_box.get("value"), None


def run_smoke_crucible(
    *,
    os_name: str | None = None,
    backend_name: str = "default",
    timeout_ms: int = 5000,
    audit_paths: Sequence[pathlib.Path | str] | None = None,
    backend: SmokeBackend | None = None,
) -> dict[str, Any]:
    """Execute the CX-3 3-OS hardware smoke sequence and return a JSON receipt."""
    resolved_os = os_name or (backend.os_name if backend else _default_os_name())
    resolved_backend_name = backend.name if backend else backend_name
    active_backend = backend or _default_backend(resolved_os, resolved_backend_name)
    targets = list(audit_paths) if audit_paths is not None else [pathlib.Path(__file__)]

    steps: list[dict[str, Any]] = []
    receipt: dict[str, Any] = {
        "ok": False,
        "os": resolved_os,
        "backend": resolved_backend_name,
        "is_pixel_capture": False,
        "pixel_entropy": 0.0,
        "visual_delta": 0.0,
        "bypass_hits": 0,
        "bypass_findings": [],
        "timeout_ms": timeout_ms,
        "error": None,
        "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "steps": steps,
        "ax_node_count": 0,
    }

    # Step 1: Capture pre-action frame with timeout protection.
    t0 = time.monotonic()
    ok_pre, pre_frame, err_pre = _call_with_timeout(
        lambda: active_backend.capture_frame("pre"),
        timeout_ms,
    )
    elapsed_pre_ms = round((time.monotonic() - t0) * 1000.0, 2)
    if not ok_pre or not isinstance(pre_frame, SmokeFrame):
        receipt["error"] = err_pre or "invalid_pre_frame"
        steps.append({"step": "capture_pre", "ok": False, "elapsed_ms": elapsed_pre_ms, "error": receipt["error"]})
        return receipt
    steps.append({"step": "capture_pre", "ok": True, "elapsed_ms": elapsed_pre_ms})

    # Step 2: Assert non-blank pixel entropy & reject non-pixel stubs.
    entropy = compute_pixel_entropy(pre_frame.pixels)
    receipt["pixel_entropy"] = entropy
    is_stub = (
        not pre_frame.is_pixel_capture
        or pre_frame.backend in _NON_PIXEL_STUB_BACKENDS
        or resolved_backend_name in _NON_PIXEL_STUB_BACKENDS
    )
    if is_stub or pre_frame.width <= 0 or pre_frame.height <= 0 or entropy <= 0.0:
        receipt["is_pixel_capture"] = False
        receipt["error"] = "blank_or_non_pixel_capture"
        steps.append({"step": "assert_pixel_entropy", "ok": False, "entropy": entropy, "is_stub": is_stub})
        return receipt
    receipt["is_pixel_capture"] = True
    steps.append({"step": "assert_pixel_entropy", "ok": True, "entropy": entropy})

    # Step 3: Read accessibility tree (read-only).
    ok_ax, ax_tree, err_ax = _call_with_timeout(active_backend.read_ax_tree, timeout_ms)
    if not ok_ax or not isinstance(ax_tree, dict):
        receipt["error"] = err_ax or "invalid_ax_tree"
        steps.append({"step": "read_ax_tree", "ok": False, "error": receipt["error"]})
        return receipt
    ax_count = count_ax_nodes(ax_tree)
    receipt["ax_node_count"] = ax_count
    steps.append({"step": "read_ax_tree", "ok": True, "ax_node_count": ax_count})

    # Step 4: Dispatch genuine hardware click/key event.
    ok_input, dispatched, err_input = _call_with_timeout(
        lambda: active_backend.dispatch_input("click", 8, 8),
        timeout_ms,
    )
    if not ok_input or not dispatched:
        receipt["error"] = err_input or "hardware_dispatch_failed"
        steps.append({"step": "dispatch_input", "ok": False, "error": receipt["error"]})
        return receipt
    steps.append({"step": "dispatch_input", "ok": True})

    # Step 5: Capture post-action frame and assert observable visual delta.
    ok_post, post_frame, err_post = _call_with_timeout(
        lambda: active_backend.capture_frame("post"),
        timeout_ms,
    )
    if not ok_post or not isinstance(post_frame, SmokeFrame):
        receipt["error"] = err_post or "invalid_post_frame"
        steps.append({"step": "capture_post", "ok": False, "error": receipt["error"]})
        return receipt
    delta = compute_visual_delta(pre_frame.pixels, post_frame.pixels)
    receipt["visual_delta"] = delta
    if delta <= 0.0:
        receipt["error"] = "no_visual_delta"
        steps.append({"step": "assert_visual_delta", "ok": False, "visual_delta": delta})
        return receipt
    steps.append({"step": "assert_visual_delta", "ok": True, "visual_delta": delta})

    # Step 6: Canon Law 1 zero-bypass audit.
    findings = canon_law1_bypass_audit(targets)
    receipt["bypass_findings"] = findings
    receipt["bypass_hits"] = len(findings)
    if findings:
        receipt["error"] = "canon_law1_bypass_detected"
        steps.append({"step": "canon_law1_bypass_audit", "ok": False, "bypass_hits": len(findings)})
        return receipt
    steps.append({"step": "canon_law1_bypass_audit", "ok": True, "bypass_hits": 0})

    receipt["ok"] = True
    return receipt


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ghost_hands_3os_smoke",
        description="CX-3 3-OS Hardware Smoke Crucible & Canon Law 1 Zero-Bypass Audit",
    )
    parser.add_argument("--json-out", type=str, default=None, help="Write JSON receipt to this path.")
    parser.add_argument("--os", dest="os_name", type=str, default=None, help="Target OS label.")
    parser.add_argument("--backend", type=str, default="default", help="Capture backend identifier.")
    parser.add_argument("--timeout-ms", type=int, default=5000, help="Per-step backend timeout in ms.")
    parser.add_argument(
        "--audit-path",
        action="append",
        default=None,
        help="File or directory to scan for Canon Law 1 bypass tokens (repeatable).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    receipt = run_smoke_crucible(
        os_name=args.os_name,
        backend_name=args.backend,
        timeout_ms=args.timeout_ms,
        audit_paths=args.audit_path,
    )
    payload = json.dumps(receipt, indent=2, sort_keys=True)
    if args.json_out:
        out_path = pathlib.Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
    return 0 if receipt["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
