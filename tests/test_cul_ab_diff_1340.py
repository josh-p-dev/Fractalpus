"""Tests for parallel 2-tab CDP A/B visual & behavioral diff runner (#1340)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.cul.ab_diff_runner import (
    DEFAULT_JOURNEY,
    TabSnapshot,
    compare_tab_snapshots,
    load_blind_assertions,
    load_journey,
    main,
    run_ab_diff,
)
from fractalpus.cul.cdp_channel import find_chromium_executable, has_websockets

REPO_ROOT = Path(__file__).resolve().parents[1]


def _chromium_cdp_available() -> bool:
    return bool(find_chromium_executable()) and has_websockets()


def _clean_snapshot(url: str = "http://127.0.0.1/app", role: str = "baseline") -> TabSnapshot:
    return TabSnapshot(
        url=url,
        role=role,
        visibility={
            "body_visible": True,
            "body_width": 1280,
            "body_height": 720,
            "interactive_total": 2,
            "interactive_visible": 2,
            "interactive_hidden": 0,
        },
        dom_state={
            "ready_state": "complete",
            "title": "App",
            "url": url,
            "text_length": 42,
            "element_count": 10,
            "text_sha256": "abc123",
        },
        screenshot_sha256="deadbeef",
        screenshot_bytes=1024,
        console_errors=[],
        network_errors=[],
        focus_stolen=0,
    )


# ---------------------------------------------------------------------------
# Schema validation: load_blind_assertions
# ---------------------------------------------------------------------------


class TestLoadBlindAssertions:
    def test_valid_canonical_expected_verdict(self, tmp_path: Path) -> None:
        p = tmp_path / "assertions.json"
        p.write_text(
            json.dumps(
                {
                    "assertions": [
                        {
                            "id": "a1",
                            "expected_verdict": "PASS",
                            "description": "healthy page",
                            "check": "visibility",
                        },
                        {
                            "id": "a2",
                            "expected_verdict": "FAIL",
                            "notes": "expected regression",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        res = load_blind_assertions(p)
        assert res["path"] == str(p)
        assert [a["id"] for a in res["assertions"]] == ["a1", "a2"]
        assert [a["expected_verdict"] for a in res["assertions"]] == ["PASS", "FAIL"]

    def test_valid_alias_expected(self, tmp_path: Path) -> None:
        p = tmp_path / "assertions.json"
        p.write_text(
            json.dumps(
                {
                    "assertions": [
                        {"id": "a1", "expected": "pass"},
                        {"id": "a2", "expected": "defect"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        res = load_blind_assertions(p)
        assert [a["expected_verdict"] for a in res["assertions"]] == ["PASS", "FAIL"]

    def test_missing_required_top_level_key(self, tmp_path: Path) -> None:
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({}), encoding="utf-8")
        with pytest.raises(ValueError, match=r"expected.*received"):
            load_blind_assertions(p)

    def test_unknown_top_level_key(self, tmp_path: Path) -> None:
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({"assertions": [], "extra": 1}), encoding="utf-8")
        with pytest.raises(ValueError, match=r"expected.*received"):
            load_blind_assertions(p)

    def test_unknown_entry_key(self, tmp_path: Path) -> None:
        p = tmp_path / "bad.json"
        p.write_text(
            json.dumps({"assertions": [{"id": "a1", "expected_verdict": "PASS", "bogus": 1}]}),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match=r"expected.*received"):
            load_blind_assertions(p)

    def test_ambiguous_both_expected_verdict_and_expected(self, tmp_path: Path) -> None:
        p = tmp_path / "bad.json"
        p.write_text(
            json.dumps(
                {"assertions": [{"id": "a1", "expected_verdict": "PASS", "expected": "pass"}]}
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match=r"both 'expected_verdict' and 'expected'"):
            load_blind_assertions(p)

    def test_empty_file(self, tmp_path: Path) -> None:
        p = tmp_path / "empty.json"
        p.write_text("   \n", encoding="utf-8")
        with pytest.raises(ValueError, match=r"empty"):
            load_blind_assertions(p)

    def test_invalid_json(self, tmp_path: Path) -> None:
        p = tmp_path / "invalid.json"
        p.write_text("{not json", encoding="utf-8")
        with pytest.raises(ValueError, match=r"Invalid JSON"):
            load_blind_assertions(p)

    def test_non_object_top_level_json(self, tmp_path: Path) -> None:
        p = tmp_path / "list.json"
        p.write_text(json.dumps([{"id": "a1", "expected_verdict": "PASS"}]), encoding="utf-8")
        with pytest.raises(ValueError, match=r"top-level JSON object"):
            load_blind_assertions(p)

    def test_empty_assertions_list(self, tmp_path: Path) -> None:
        p = tmp_path / "empty_list.json"
        p.write_text(json.dumps({"assertions": []}), encoding="utf-8")
        with pytest.raises(ValueError, match=r"must not be empty"):
            load_blind_assertions(p)

    def test_duplicate_assertion_id(self, tmp_path: Path) -> None:
        p = tmp_path / "dup.json"
        p.write_text(
            json.dumps(
                {
                    "assertions": [
                        {"id": "dup", "expected_verdict": "PASS"},
                        {"id": "dup", "expected_verdict": "FAIL"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match=r"Duplicate assertion id"):
            load_blind_assertions(p)

    def test_invalid_verdict_string(self, tmp_path: Path) -> None:
        p = tmp_path / "bad_verdict.json"
        p.write_text(
            json.dumps({"assertions": [{"id": "a1", "expected_verdict": "MAYBE"}]}),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match=r"invalid 'expected_verdict'"):
            load_blind_assertions(p)


# ---------------------------------------------------------------------------
# Journey loader: load_journey
# ---------------------------------------------------------------------------


class TestLoadJourney:
    def test_default_journey_when_none(self) -> None:
        assert load_journey(None) == DEFAULT_JOURNEY

    def test_valid_actions(self, tmp_path: Path) -> None:
        p = tmp_path / "journey.json"
        steps = [
            {"action": "wait_ready"},
            {"action": "click", "selector": "#launch-btn"},
            {"action": "type", "selector": "#name", "text": "alice"},
            {"action": "eval", "expression": "1 + 1"},
            {"action": "wait", "seconds": 0.05},
        ]
        p.write_text(json.dumps(steps), encoding="utf-8")
        assert load_journey(p) == steps

    def test_invalid_action_raises(self, tmp_path: Path) -> None:
        p = tmp_path / "journey.json"
        p.write_text(json.dumps([{"action": "teleport"}]), encoding="utf-8")
        with pytest.raises(ValueError, match=r"Unsupported journey action"):
            load_journey(p)


# ---------------------------------------------------------------------------
# Diff engine: compare_tab_snapshots
# ---------------------------------------------------------------------------


class TestCompareTabSnapshots:
    def test_identical_clean_snapshots_pass(self) -> None:
        base = _clean_snapshot(role="baseline")
        cand = _clean_snapshot(role="candidate")
        receipt = compare_tab_snapshots(base, cand)
        assert receipt.verdict == "PASS"
        assert receipt.ok is True
        assert receipt.regressions == []
        assert receipt.focus_stolen == 0

    def test_visibility_regression_fails(self) -> None:
        base = _clean_snapshot(role="baseline")
        cand = _clean_snapshot(role="candidate")
        cand.visibility["interactive_visible"] = 1
        cand.visibility["interactive_hidden"] = 1
        receipt = compare_tab_snapshots(base, cand)
        assert receipt.verdict == "FAIL"
        assert receipt.ok is False
        assert receipt.checks["visibility"]["ok"] is False
        assert any(r["check"] == "visibility" for r in receipt.regressions)

    def test_dom_state_regression_fails(self) -> None:
        base = _clean_snapshot(role="baseline")
        cand = _clean_snapshot(role="candidate")
        cand.dom_state["text_length"] = 0
        receipt = compare_tab_snapshots(base, cand)
        assert receipt.verdict == "FAIL"
        assert receipt.checks["dom_state"]["ok"] is False
        assert any(r["check"] == "dom_state" for r in receipt.regressions)

    def test_screenshot_hash_difference_recorded(self) -> None:
        base = _clean_snapshot(role="baseline")
        cand = _clean_snapshot(role="candidate")
        cand.screenshot_sha256 = "cafebabe"
        receipt = compare_tab_snapshots(base, cand)
        assert receipt.checks["screenshot"]["identical"] is False
        assert receipt.checks["screenshot"]["baseline_sha256"] == "deadbeef"
        assert receipt.checks["screenshot"]["candidate_sha256"] == "cafebabe"
        assert receipt.checks["screenshot"]["ok"] is True

    def test_console_error_regression_fails(self) -> None:
        base = _clean_snapshot(role="baseline")
        cand = _clean_snapshot(role="candidate")
        cand.console_errors = ["TypeError: boom"]
        receipt = compare_tab_snapshots(base, cand)
        assert receipt.verdict == "FAIL"
        assert receipt.checks["console_errors"]["ok"] is False
        assert any(r["check"] == "console_errors" for r in receipt.regressions)

    def test_network_error_regression_fails(self) -> None:
        base = _clean_snapshot(role="baseline")
        cand = _clean_snapshot(role="candidate")
        cand.network_errors = ["500 /api/state"]
        receipt = compare_tab_snapshots(base, cand)
        assert receipt.verdict == "FAIL"
        assert receipt.checks["network_errors"]["ok"] is False
        assert any(r["check"] == "network_errors" for r in receipt.regressions)

    @pytest.mark.parametrize("base_focus,cand_focus", [(1, 0), (0, 2)])
    def test_focus_stolen_fails(self, base_focus: int, cand_focus: int) -> None:
        base = _clean_snapshot(role="baseline")
        cand = _clean_snapshot(role="candidate")
        base.focus_stolen = base_focus
        cand.focus_stolen = cand_focus
        receipt = compare_tab_snapshots(base, cand)
        assert receipt.verdict == "FAIL"
        assert receipt.focus_stolen == base_focus + cand_focus
        assert receipt.checks["focus_preservation"]["ok"] is False

    @pytest.mark.parametrize("which", ["baseline", "candidate"])
    def test_tab_error_fails(self, which: str) -> None:
        base = _clean_snapshot(role="baseline")
        cand = _clean_snapshot(role="candidate")
        if which == "baseline":
            base.error = "navigation timeout"
        else:
            cand.error = "target crashed"
        receipt = compare_tab_snapshots(base, cand)
        assert receipt.verdict == "FAIL"
        assert receipt.checks["tab_error"]["ok"] is False

    def test_blind_assertion_scoring_match_and_mismatch(self) -> None:
        base = _clean_snapshot(role="baseline")
        cand = _clean_snapshot(role="candidate")
        matching = {"assertions": [{"id": "a1", "expected_verdict": "PASS", "check": "visibility"}]}
        r_match = compare_tab_snapshots(base, cand, assertions=matching)
        assert r_match.verdict == "PASS"
        assert r_match.assertions_applied == 1
        assert r_match.assertion_results[0]["passed"] is True

        mismatching = {"assertions": [{"id": "a1", "expected_verdict": "FAIL", "check": "visibility"}]}
        r_mismatch = compare_tab_snapshots(base, cand, assertions=mismatching)
        assert r_mismatch.verdict == "FAIL"
        assert r_mismatch.assertion_results[0]["passed"] is False


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------


class TestCLIWiring:
    def test_cli_help_lists_expected_flags(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "fractalpus_cli.py"), "cul", "ab-diff", "--help"],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
        )
        assert proc.returncode == 0
        for flag in (
            "--baseline-url",
            "--candidate-url",
            "--assertions-path",
            "--rubric-path",
            "--journey-path",
            "--json",
        ):
            assert flag in proc.stdout, f"Missing {flag} in help output: {proc.stdout}"

    def test_main_pass_and_fail_and_output_file(self, tmp_path: Path) -> None:
        out_pass = tmp_path / "pass.json"
        pass_receipt = compare_tab_snapshots(_clean_snapshot(), _clean_snapshot(role="candidate"))

        async def _fake_pass(*_a, **_kw):
            return pass_receipt

        with patch("fractalpus.cul.ab_diff_runner.run_ab_diff", side_effect=_fake_pass):
            rc = main(
                [
                    "--baseline-url",
                    "http://127.0.0.1/a",
                    "--candidate-url",
                    "http://127.0.0.1/b",
                    "--output",
                    str(out_pass),
                    "--json",
                ]
            )
        assert rc == 0
        assert json.loads(out_pass.read_text(encoding="utf-8"))["verdict"] == "PASS"

        cand_fail = _clean_snapshot(role="candidate")
        cand_fail.visibility["interactive_visible"] = 0
        fail_receipt = compare_tab_snapshots(_clean_snapshot(), cand_fail)

        async def _fake_fail(*_a, **_kw):
            return fail_receipt

        with patch("fractalpus.cul.ab_diff_runner.run_ab_diff", side_effect=_fake_fail):
            rc_fail = main(
                [
                    "--baseline-url",
                    "http://127.0.0.1/a",
                    "--candidate-url",
                    "http://127.0.0.1/b",
                ]
            )
        assert rc_fail == 1


# ---------------------------------------------------------------------------
# Live real-browser test
# ---------------------------------------------------------------------------


_HEALTHY_HTML = (
    "<!doctype html><html><head><title>AB Diff Test</title></head>"
    "<body><main><h1>Hello</h1><button id='launch-btn'>Launch</button></main></body></html>"
)
_HIDDEN_HTML = (
    "<!doctype html><html><head><title>AB Diff Test</title></head>"
    "<body><main><h1>Hello</h1>"
    "<button id='launch-btn' style='display:none'>Launch</button>"
    "</main></body></html>"
)


def _start_test_server():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/baseline" or self.path == "/candidate-healthy":
                body = _HEALTHY_HTML.encode("utf-8")
            elif self.path == "/candidate-hidden":
                body = _HIDDEN_HTML.encode("utf-8")
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


@pytest.mark.skipif(not _chromium_cdp_available(), reason="Chromium/CDP or websockets unavailable")
def test_live_browser_ab_diff_pass_and_visibility_regression() -> None:
    server = _start_test_server()
    try:
        host, port = server.server_address
        base_url = f"http://{host}:{port}/baseline"
        healthy_url = f"http://{host}:{port}/candidate-healthy"
        hidden_url = f"http://{host}:{port}/candidate-hidden"

        pass_receipt = asyncio.run(run_ab_diff(base_url, healthy_url, headless=True, timeout=20.0))
        assert pass_receipt.verdict == "PASS", pass_receipt.to_dict()
        assert pass_receipt.focus_stolen == 0

        fail_receipt = asyncio.run(run_ab_diff(base_url, hidden_url, headless=True, timeout=20.0))
        assert fail_receipt.verdict == "FAIL", fail_receipt.to_dict()
        assert fail_receipt.focus_stolen == 0
        assert any(r["check"] == "visibility" for r in fail_receipt.regressions)
    finally:
        server.shutdown()
        server.server_close()
