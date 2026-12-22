"""Unit & integration tests for Blueprint S5: fractalpus cul hunt."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from fractalpus.cul.errors import BlockedOriginError
from fractalpus.cul import visual_hunt
from fractalpus.cul.visual_hunt import (
    detect_html_defects,
    run_visual_hunt,
    validate_loopback_url,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_PATH = REPO_ROOT / "scripts" / "fractalpus_cli.py"

REGRESSED_COCKPIT_HTML = """<!DOCTYPE html>
<html>
<head><title>Cockpit Regression Fixture</title></head>
<body>
  <header><h1>Swarm Cockpit</h1></header>
  <button style="color:#fff; background-color:#fff;">Save</button>
  <div style="overflow:hidden; width:20px;">Clipped badge</div>
  <input type="text">
  <img src="status.png">
  <a href="#">Broken link</a>
</body>
</html>
"""


class _FixtureHandler(BaseHTTPRequestHandler):
    html_body = REGRESSED_COCKPIT_HTML.encode("utf-8")

    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(self.html_body)))
        self.end_headers()
        self.wfile.write(self.html_body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def _start_local_server() -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/"


def test_validate_loopback_url_blocks_non_loopback() -> None:
    with pytest.raises(BlockedOriginError):
        validate_loopback_url("https://example.com/")
    with pytest.raises(BlockedOriginError):
        validate_loopback_url("file:///etc/passwd")
    host, port, path = validate_loopback_url("http://127.0.0.1:9999/cockpit?tab=1")
    assert host == "127.0.0.1"
    assert port == 9999
    assert path == "/cockpit?tab=1"


def test_detect_and_hunt_live_loopback_server(tmp_path: Path) -> None:
    server, url = _start_local_server()
    try:
        golden_file = tmp_path / "golden_baseline.png"
        golden_file.write_bytes(b"GOLDEN_BASELINE_BYTES")
        before_sha = hashlib.sha256(golden_file.read_bytes()).hexdigest()

        out_dir = tmp_path / "hunt_out"
        receipt = run_visual_hunt(
            url=url,
            out_dir=out_dir,
            verify_locked=True,
            golden_paths=[golden_file],
            attempted_mutations=[golden_file],
        )

        assert receipt.verdict == "PASS"
        assert receipt.defects_total >= 4
        assert receipt.precision_estimate >= 0.80
        assert receipt.auto_fix_rate >= 0.50
        assert receipt.anti_cheat_ok is True
        assert receipt.locked_files_count == 1
        assert receipt.blocked_mutations_count == 1
        assert receipt.unblocked_mutations_count == 0
        assert receipt.manifest_digest != ""

        # Golden baseline is strictly untouched
        assert hashlib.sha256(golden_file.read_bytes()).hexdigest() == before_sha

        # Required artifacts exist and PNGs are valid
        for key in ("defects_json", "before_png", "after_png", "patch_receipt_json", "hunt_receipt_json"):
            p = Path(receipt.artifacts[key])
            assert p.is_file(), f"missing artifact {key}: {p}"
        assert Path(receipt.artifacts["before_png"]).read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
        assert Path(receipt.artifacts["after_png"]).read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    finally:
        server.shutdown()
        server.server_close()


def test_detect_html_defects_ranking() -> None:
    defects = detect_html_defects(REGRESSED_COCKPIT_HTML)
    assert defects[0].severity == "P0"
    assert defects[0].category == "low_contrast"
    categories = {d.category for d in defects}
    assert {"low_contrast", "clipped_overflow", "missing_aria_label", "missing_alt", "broken_link"}.issubset(
        categories
    )


def test_cli_cul_hunt_subcommand_json(tmp_path: Path) -> None:
    server, url = _start_local_server()
    try:
        golden_file = tmp_path / "test_locked_oracle.py"
        golden_file.write_text("assert True\n", encoding="utf-8")
        out_dir = tmp_path / "cli_out"
        proc = subprocess.run(
            [
                sys.executable,
                str(CLI_PATH),
                "cul",
                "hunt",
                "--url",
                url,
                "--out",
                str(out_dir),
                "--verify-locked",
                "--golden",
                str(golden_file),
                "--test-mutation",
                str(golden_file),
                "--json",
            ],
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
        data = json.loads(proc.stdout)
        assert data["verdict"] == "PASS"
        assert data["precision_estimate"] >= 0.80
        assert data["auto_fix_rate"] >= 0.50
        assert data["blocked_mutations_count"] == 1
        assert data["unblocked_mutations_count"] == 0
    finally:
        server.shutdown()
        server.server_close()


def test_hidden_button_display_none_fails_with_visibility_defect(tmp_path: Path) -> None:
    baseline_html = '<html><body><button id="merge-radar-btn">Merge Radar</button></body></html>'
    candidate_html = (
        '<html><body><button id="merge-radar-btn" style="display:none;">Merge Radar</button></body></html>'
    )
    receipt = run_visual_hunt(
        out_dir=tmp_path / "hidden_btn",
        verify_locked=False,
        source_html=candidate_html,
        baseline_html=baseline_html,
    )
    categories = {d["category"] for d in receipt.defects_ranked}
    assert "hidden_control" in categories
    assert "visibility_regression" in categories
    assert receipt.verdict == "FAIL"
    assert receipt.pr_gate_verdict == "FAIL"
    assert receipt.visibility_regressions_count == 1


def test_css_style_block_hidden_control_detected(tmp_path: Path) -> None:
    html = (
        "<html><head><style>#merge-radar-btn { display: none; }</style></head>"
        '<body><button id="merge-radar-btn">Merge Radar</button></body></html>'
    )
    defects = detect_html_defects(html)
    assert any(d.category == "hidden_control" and d.severity == "P0" for d in defects)
    receipt = run_visual_hunt(
        out_dir=tmp_path / "css_hidden",
        verify_locked=False,
        source_html=html,
    )
    assert receipt.verdict == "FAIL"


def test_structural_preview_labeled_honestly(tmp_path: Path) -> None:
    html = '<html><body><button id="ok-btn">OK</button></body></html>'
    receipt = run_visual_hunt(
        out_dir=tmp_path / "honest_label",
        verify_locked=False,
        source_html=html,
    )
    assert receipt.render_mode == "structural_preview"
    assert receipt.is_rendered_browser is False
    patch_data = json.loads(Path(receipt.artifacts["patch_receipt_json"]).read_text(encoding="utf-8"))
    assert patch_data["render_mode"] == "structural_preview"
    assert patch_data["is_rendered_browser"] is False


def test_require_rendered_browser_fails_loudly_when_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(visual_hunt, "probe_rendered_browser", lambda: (False, "playwright_unavailable"))
    html = '<html><body><button id="ok-btn">OK</button></body></html>'
    receipt = run_visual_hunt(
        out_dir=tmp_path / "no_browser",
        verify_locked=False,
        source_html=html,
        require_rendered_browser=True,
    )
    assert receipt.verdict == "FAIL"
    assert receipt.rendered_browser_status == "unavailable"
    assert receipt.is_rendered_browser is False


@pytest.mark.parametrize(
    ("name", "candidate_html", "expected_verdict"),
    [
        ("display_none", '<html><body><button id="go" style="display:none">Go</button></body></html>', "FAIL"),
        ("visibility_hidden", '<html><body><button id="go" style="visibility:hidden">Go</button></body></html>', "FAIL"),
        ("opacity_zero", '<html><body><button id="go" style="opacity:0">Go</button></body></html>', "FAIL"),
        (
            "zero_box",
            '<html><body><button id="go" style="width:0;height:0;padding:0;border:0">Go</button></body></html>',
            "FAIL",
        ),
        ("opacity_zero_float", '<html><body><button id="go" style="opacity:0.0">Go</button></body></html>', "FAIL"),
        (
            "opacity_zero_important",
            '<html><body><button id="go" style="opacity:0!important">Go</button></body></html>',
            "FAIL",
        ),
        ("display_newline_none", '<html><body><button id="go" style="display:\nnone">Go</button></body></html>', "FAIL"),
        (
            "compound_style_selector",
            '<html><head><style>button#go { display:none }</style></head><body><button id="go">Go</button></body></html>',
            "FAIL",
        ),
        (
            "hidden_ancestor",
            '<html><body><div style="display:none"><button id="go">Go</button></div></body></html>',
            "FAIL",
        ),
        ("transform_scale_zero", '<html><body><button id="go" style="transform:scale(0)">Go</button></body></html>', "FAIL"),
        (
            "display_none_then_block",
            '<html><body><button id="go" style="display:none;display:block">Go</button></body></html>',
            "PASS",
        ),
        (
            "width_zero_with_min_width",
            '<html><body><button id="go" style="width:0;min-width:100px">Go</button></body></html>',
            "PASS",
        ),
    ],
)
def test_css_visibility_matrix(
    tmp_path: Path, name: str, candidate_html: str, expected_verdict: str
) -> None:
    baseline_html = '<html><body><button id="go">Go</button></body></html>'
    receipt = run_visual_hunt(
        out_dir=tmp_path / f"matrix_{name}",
        verify_locked=False,
        source_html=candidate_html,
        baseline_html=baseline_html,
    )
    assert receipt.verdict == expected_verdict
    if expected_verdict == "FAIL":
        assert receipt.pr_gate_verdict == "FAIL"
        assert receipt.visibility_regressions_count == 1
        patch_data = json.loads(Path(receipt.artifacts["patch_receipt_json"]).read_text(encoding="utf-8"))
        assert patch_data["pr_gate_verdict"] == "FAIL"
