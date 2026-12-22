"""Unit tests for scripts/cul_live_ui_bug_hunter.py (#1226)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import pytest

_MODULE_PATH = Path(__file__).resolve().parent.parent / "scripts" / "cul_live_ui_bug_hunter.py"
_SPEC = importlib.util.spec_from_file_location("cul_live_ui_bug_hunter", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
bug_hunter = importlib.util.module_from_spec(_SPEC)
sys.modules["cul_live_ui_bug_hunter"] = bug_hunter
_SPEC.loader.exec_module(bug_hunter)


def test_self_hosted_interactive_probe_passes() -> None:
    result = bug_hunter.run_bug_hunter()
    assert result["passed"] is True
    assert result["self_hosted"] is True
    assert result["honesty_label"] == "fixture_only"
    assert result["foreground_stolen"] is None
    assert result["console_errors"] == 0
    assert result["error"] is None
    assert result["viewports_checked"] == ["1280x720", "390x844"]
    kinds = [item["kind"] for item in result["interactions"]]
    assert kinds == [
        "click_tab",
        "filter_search",
        "submit_form",
        "switch_viewport",
        "empty_state",
        "error_state",
    ]
    assert all(item["ok"] is True for item in result["interactions"])


def test_cli_json_smoke(capsys: pytest.CaptureFixture[str]) -> None:
    rc = bug_hunter.main(["--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["tool"] == "cul_live_ui_bug_hunter"
    assert payload["passed"] is True
    assert payload["foreground_stolen"] is None
    assert payload["console_errors"] == 0


def test_unreachable_url_fails_cleanly() -> None:
    result = bug_hunter.run_bug_hunter(url="http://127.0.0.1:1")
    assert result["passed"] is False
    assert result["console_errors"] >= 1
    assert result["error"] is not None
