"""Tests for Gen 3 Track N1: SmartScript Depot v0.3.0 Studio bridge & CLI."""

from __future__ import annotations

import hashlib
import importlib
import json
import subprocess
import sys
import types
import urllib.request
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _has_real_studio() -> bool:
    try:
        import smartscript_depot.studio  # noqa: F401
    except Exception:
        return False
    return True


def _run_cli(argv: list[str]) -> tuple[int, str]:
    """Run fractalpus.commands.studio_cmd or main CLI in-process via subprocess."""
    code = (
        "import sys; "
        f"sys.argv = ['fractalpus'] + {argv!r}; "
        "from fractalpus.cli import main; "
        "raise SystemExit(main())"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode, (proc.stdout + proc.stderr)


# ---------------------------------------------------------------------------
# 1. Lazy-import guarantee
# ---------------------------------------------------------------------------


def test_lazy_import_studio_cmd_does_not_load_bridge_or_depot() -> None:
    code = (
        "import sys; "
        "import fractalpus.commands.studio_cmd; "
        "assert 'smartscript_depot' not in sys.modules, 'smartscript_depot eagerly loaded'; "
        "assert 'smartscript_depot.studio' not in sys.modules, 'smartscript_depot.studio eagerly loaded'; "
        "assert 'fractalpus.bridges.ssdepot_v030_studio' not in sys.modules, "
        "'ssdepot_v030_studio eagerly loaded by studio_cmd'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_lazy_import_bridge_does_not_load_smartscript_depot() -> None:
    code = (
        "import sys; "
        "import fractalpus.bridges.ssdepot_v030_studio; "
        "assert 'smartscript_depot' not in sys.modules, 'smartscript_depot eagerly loaded'; "
        "assert 'smartscript_depot.studio' not in sys.modules, 'smartscript_depot.studio eagerly loaded'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


# ---------------------------------------------------------------------------
# 2. Isolated wheel / <0.3 graceful fallback
# ---------------------------------------------------------------------------


def test_missing_smartscript_depot_fails_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from fractalpus.bridges import ssdepot_v030_studio as bridge

    real_import = importlib.import_module

    def fake_import(name: str, package: str | None = None) -> Any:
        if name == "smartscript_depot" or name.startswith("smartscript_depot."):
            raise ImportError(f"No module named {name!r}")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", fake_import)
    monkeypatch.delitem(sys.modules, "smartscript_depot", raising=False)
    monkeypatch.delitem(sys.modules, "smartscript_depot.studio", raising=False)

    probe = bridge.probe_studio_capability()
    assert probe["installed"] is False
    assert probe["available"] is False
    assert probe["ok"] is False
    assert probe["missing_hint"]

    inspection = bridge.inspect_studio(repo_root=tmp_path)
    assert inspection["installed"] is False
    assert inspection["available"] is False
    assert inspection["missing_hint"]
    assert inspection["scripts_count"] == 0
    assert inspection["traces_count"] == 0

    exported = bridge.export_studio_html(tmp_path / "out.html", repo_root=tmp_path)
    assert exported["ok"] is False
    assert exported["installed"] is False
    assert exported["available"] is False
    assert exported["missing_hint"]

    launched = bridge.launch_studio_server(
        host="127.0.0.1", port=0, repo_root=tmp_path, open_browser=False
    )
    assert launched["ok"] is False
    assert launched["installed"] is False
    assert launched["available"] is False
    assert launched["missing_hint"]


def test_partial_pre_v03_smartscript_depot_fails_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from fractalpus.bridges import ssdepot_v030_studio as bridge

    fake_pkg = types.ModuleType("smartscript_depot")
    fake_pkg.__version__ = "0.2.0"

    real_import = importlib.import_module

    def fake_import(name: str, package: str | None = None) -> Any:
        if name == "smartscript_depot":
            return fake_pkg
        if name == "smartscript_depot.studio" or name.startswith("smartscript_depot.studio."):
            raise ImportError(f"No module named {name!r}")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", fake_import)
    monkeypatch.setitem(sys.modules, "smartscript_depot", fake_pkg)
    monkeypatch.delitem(sys.modules, "smartscript_depot.studio", raising=False)

    probe = bridge.probe_studio_capability()
    assert probe["installed"] is True
    assert probe["available"] is False
    assert probe["ok"] is False
    assert probe["version"] == "0.2.0"
    assert probe["missing_hint"]


# ---------------------------------------------------------------------------
# 3. CLI registration & help / inspect / status / export
# ---------------------------------------------------------------------------


def test_cli_studio_registered_and_help_exits_zero() -> None:
    from fractalpus.commands import studio_cmd

    assert studio_cmd.COMMAND_SPEC.name == "studio"

    code, out = _run_cli(["studio", "--help"])
    assert code == 0, out
    assert "studio" in out.lower()


def test_cli_studio_inspect_and_status_json(tmp_path: Path) -> None:
    for sub in ("inspect", "status"):
        code, out = _run_cli(["studio", sub, "--repo-root", str(tmp_path), "--json"])
        assert code == 0, out
        payload = json.loads(out)
        assert isinstance(payload, dict)
        assert "installed" in payload
        assert "available" in payload
        assert "scripts_count" in payload
        assert "traces_count" in payload


def test_cli_studio_export_html_flag(tmp_path: Path) -> None:
    out_file = tmp_path / "studio_cli.html"
    code, out = _run_cli(
        [
            "studio",
            "--export-html",
            str(out_file),
            "--repo-root",
            str(tmp_path),
            "--json",
        ]
    )
    payload = json.loads(out)
    assert isinstance(payload, dict)
    assert "ok" in payload
    assert "available" in payload
    if payload["ok"]:
        assert code == 0
        assert out_file.is_file()
        assert out_file.stat().st_size == payload["bytes_written"]
    else:
        assert payload["missing_hint"]


# ---------------------------------------------------------------------------
# 4. Loopback safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "192.168." + "1.10", "example.com"])
def test_launch_studio_server_refuses_non_loopback_host(
    bad_host: str, tmp_path: Path
) -> None:
    from fractalpus.bridges import ssdepot_v030_studio as bridge

    result = bridge.launch_studio_server(
        host=bad_host,
        port=0,
        repo_root=tmp_path,
        open_browser=False,
        duration_seconds=0.1,
    )
    assert result["ok"] is False
    error_text = str(result.get("error") or result.get("missing_hint") or "").lower()
    assert "loopback" in error_text or "127.0.0.1" in error_text or "host" in error_text


# ---------------------------------------------------------------------------
# 5. Real unmocked live tests (only skipped when smartscript_depot.studio absent)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _has_real_studio(), reason="smartscript_depot.studio not installed")
def test_live_inspect_studio_discovers_repo_state() -> None:
    from fractalpus.bridges import ssdepot_v030_studio as bridge

    info = bridge.inspect_studio(repo_root=REPO_ROOT)
    assert info["installed"] is True
    assert info["available"] is True
    assert info["ok"] is True
    assert info["scripts_count"] >= 0
    assert info["traces_count"] >= 0
    assert isinstance(info["scripts"], list)
    assert isinstance(info["traces"], list)
    assert isinstance(info["scanned_dirs"], list)


@pytest.mark.skipif(not _has_real_studio(), reason="smartscript_depot.studio not installed")
def test_live_export_studio_html_matches_sha256_and_size(tmp_path: Path) -> None:
    from fractalpus.bridges import ssdepot_v030_studio as bridge

    out_path = tmp_path / "studio.html"
    receipt = bridge.export_studio_html(
        out_path, repo_root=REPO_ROOT, title="Fractalpus Live Studio Test"
    )
    assert receipt["ok"] is True
    assert receipt["available"] is True
    assert out_path.is_file()

    raw = out_path.read_bytes()
    assert len(raw) == receipt["bytes_written"]
    assert hashlib.sha256(raw).hexdigest() == receipt["sha256"]

    html = raw.decode("utf-8")
    assert "<html" in html.lower()
    assert "fractalpus-studio-state" in html


@pytest.mark.skipif(not _has_real_studio(), reason="smartscript_depot.studio not installed")
def test_live_loopback_studio_server_responds_html_and_json() -> None:
    from smartscript_depot.studio import (
        SSEEventBroker,
        StudioAPI,
        StudioServer,
        build_studio_registry,
    )

    registry = build_studio_registry()
    broker = SSEEventBroker()
    api = StudioAPI(registry=registry, broker=broker)
    server = StudioServer(
        host="127.0.0.1",
        port=0,
        allow_non_loopback=False,
        api=api,
        broker=broker,
    )
    server.start_background()
    try:
        port = int(server.port)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
            assert resp.status == 200
            body = resp.read().decode("utf-8")
            assert "<html" in body.lower()

        api_paths = ("/api/packs", "/api/scripts", "/api/state", "/api/health", "/api/status")
        json_ok = False
        for path in api_paths:
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}{path}", timeout=5
                ) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        assert isinstance(data, (dict, list))
                        json_ok = True
                        break
            except Exception:
                continue
        assert json_ok, f"No live JSON API endpoint answered 200 from {api_paths}"
    finally:
        server.stop()
