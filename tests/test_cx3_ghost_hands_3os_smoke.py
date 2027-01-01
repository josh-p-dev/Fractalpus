"""Tests for CX-3 3-OS Hardware Smoke Crucible & Canon Law 1 CI workflow."""

from __future__ import annotations

import json
import pathlib
import time

from fractalpus.crucibles import ghost_hands_3os_smoke as smoke

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_WORKFLOW_PATH = _REPO_ROOT / ".github" / "workflows" / "ghost-hands-3os-smoke.yml"


def _make_frame(seed: int, backend: str = "native_capture", is_pixel: bool = True) -> smoke.SmokeFrame:
    width, height = 8, 8
    raw = bytes(((i * 31 + seed) % 256) for i in range(width * height * 3))
    return smoke.SmokeFrame(
        width=width,
        height=height,
        pixels=raw,
        is_pixel_capture=is_pixel,
        backend=backend,
    )


def test_smoke_positive_path(tmp_path: pathlib.Path) -> None:
    clean_file = tmp_path / "clean.py"
    clean_file.write_text("VALUE = 42\n", encoding="utf-8")

    state = {"acted": False}
    backend = smoke.SmokeBackend(
        name="native_capture",
        os_name="windows",
        capture_frame=lambda phase: _make_frame(10 if not state["acted"] else 200),
        read_ax_tree=lambda: {"role": "window", "children": [{"role": "button"}]},
        dispatch_input=lambda kind, x, y: state.__setitem__("acted", True) or True,
    )

    receipt = smoke.run_smoke_crucible(
        backend=backend,
        audit_paths=[clean_file],
        timeout_ms=2000,
    )
    assert receipt["ok"] is True
    assert receipt["is_pixel_capture"] is True
    assert receipt["pixel_entropy"] > 0.0
    assert receipt["visual_delta"] > 0.0
    assert receipt["bypass_hits"] == 0
    assert receipt["bypass_findings"] == []
    assert receipt["ax_node_count"] == 2
    assert receipt["error"] is None


def test_smoke_rejects_blank_and_win32_system_metrics_stub() -> None:
    blank_backend = smoke.SmokeBackend(
        name="native_capture",
        os_name="windows",
        capture_frame=lambda phase: smoke.SmokeFrame(
            width=8,
            height=8,
            pixels=b"\x00" * (8 * 8 * 3),
            is_pixel_capture=True,
            backend="native_capture",
        ),
        read_ax_tree=lambda: {"role": "window"},
        dispatch_input=lambda kind, x, y: True,
    )
    blank_receipt = smoke.run_smoke_crucible(backend=blank_backend)
    assert blank_receipt["ok"] is False
    assert blank_receipt["is_pixel_capture"] is False
    assert blank_receipt["error"] == "blank_or_non_pixel_capture"

    stub_receipt = smoke.run_smoke_crucible(
        os_name="windows",
        backend_name="win32_system_metrics",
    )
    assert stub_receipt["ok"] is False
    assert stub_receipt["is_pixel_capture"] is False
    assert stub_receipt["error"] == "blank_or_non_pixel_capture"


def test_smoke_detects_canon_law1_bypass_tokens(tmp_path: pathlib.Path) -> None:
    tokens = [
        "AXUIElement" + "PerformAction",
        "xdo" + "tool",
        "Runtime." + "evaluate",
        "WM_" + "SETTEXT",
        "blender --back" + "ground --python",
        "reaper -render" + "project",
        "fluid" + "synth",
    ]
    for idx, token in enumerate(tokens):
        bad_file = tmp_path / f"bad_{idx}.py"
        bad_file.write_text(f"# forbidden: {token}\n", encoding="utf-8")
        receipt = smoke.run_smoke_crucible(audit_paths=[bad_file])
        assert receipt["ok"] is False
        assert receipt["bypass_hits"] >= 1
        assert receipt["error"] == "canon_law1_bypass_detected"
        assert any(f["token"] == token for f in receipt["bypass_findings"])


def test_smoke_backend_timeout() -> None:
    def _slow_capture(phase: str) -> smoke.SmokeFrame:
        time.sleep(0.5)
        return _make_frame(50)

    backend = smoke.SmokeBackend(
        name="slow_backend",
        os_name="macos",
        capture_frame=_slow_capture,
        read_ax_tree=lambda: {"role": "window"},
        dispatch_input=lambda kind, x, y: True,
    )
    t0 = time.monotonic()
    receipt = smoke.run_smoke_crucible(backend=backend, timeout_ms=50)
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert receipt["ok"] is False
    assert receipt["error"] == "timeout"
    assert receipt["os"] == "macos"
    assert receipt["backend"] == "slow_backend"
    assert receipt["timeout_ms"] == 50
    assert elapsed_ms < 450.0


def test_smoke_cli_json_out(tmp_path: pathlib.Path) -> None:
    out_file = tmp_path / "receipt.json"
    exit_code = smoke.main(
        [
            "--os",
            "linux",
            "--backend",
            "x11_xvfb",
            "--timeout-ms",
            "2000",
            "--json-out",
            str(out_file),
        ]
    )
    assert exit_code == 0
    assert out_file.exists()
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["ok"] is True
    assert data["os"] == "linux"
    assert data["backend"] == "x11_xvfb"
    assert data["bypass_hits"] == 0
    assert data["is_pixel_capture"] is True


def test_workflow_structure_stdlib_only() -> None:
    assert _WORKFLOW_PATH.exists()
    text = _WORKFLOW_PATH.read_text(encoding="utf-8")
    for required in (
        "windows-latest",
        "macos-latest",
        "ubuntu-latest",
        "Xvfb",
        "ghost_hands_3os_smoke",
        "actions/upload-artifact",
    ):
        assert required in text, f"Missing required workflow token: {required}"
