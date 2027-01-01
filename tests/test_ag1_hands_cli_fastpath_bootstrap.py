"""Real behavioral smoke tests for AG-1 (#7962): cli_fastpath hands bootstrap & browser-farm."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus import cli_fastpath


def test_load_hands_bootstrap_exposes_required_methods() -> None:
    ab = cli_fastpath._load_hands_bootstrap()
    assert ab is not None
    for attr in (
        "probe_ghost_hands_readiness",
        "discover_desktop_windows",
        "capture_desktop_surface",
        "dispatch_hands_attach",
        "evaluate_hands_policy",
        "dispatch_hands_act",
        "dispatch_hands_desktop",
        "dispatch_hands_browse",
    ):
        assert callable(getattr(ab, attr, None)), f"Missing callable {attr} on hands bootstrap"


def test_hands_status_windows_capture_attach_browser_farm_fastpath(capsys, tmp_path: Path) -> None:
    cases = [
        ["hands", "status", "--repo", str(tmp_path), "--no-cdp-probe", "--json"],
        ["hands", "windows", "--repo", str(tmp_path), "--json"],
        ["hands", "capture", "--repo", str(tmp_path), "--json"],
        ["hands", "attach", "--repo", str(tmp_path), "--port", "1", "--json"],
        ["hands", "browser-farm", "--repo", str(tmp_path), "--json"],
    ]
    for argv in cases:
        rc = cli_fastpath.dispatch_lazy_cli(argv, get_cli_mod=lambda: None)
        captured = capsys.readouterr()
        assert rc is not None, f"Fastpath did not handle {argv}"
        payload = json.loads(captured.out)
        assert isinstance(payload, dict)
        if argv[1] == "status":
            assert rc == 0
            assert "desktop" in payload
            assert "browser" in payload
        elif argv[1] == "windows":
            assert rc == 0
            assert payload.get("ok") is True
        elif argv[1] == "attach":
            assert rc == 0
            assert payload.get("ok") is True
            assert "cdp_endpoint" in payload
        elif argv[1] == "browser-farm":
            assert rc == 0
            assert payload.get("ok") is True
            assert payload.get("manager") == "BrowserFarm"
        elif argv[1] == "capture":
            assert "backend" in payload
