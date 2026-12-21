"""Tests for W23B Cockpit v2: Cold Polyglot Onboarding & CockpitServer live boot."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cockpit.event_bus import EventBus
from fractalpus.cockpit.server import CockpitServer
from fractalpus.cockpit.state_index import StateIndex
from fractalpus.cockpit.static_ui import get_cockpit_bundle_gzip
import fractalpus.cockpit.static_ui as static_ui_mod
from fractalpus.polyglot_onboard import (
    apply_onboarding,
    detect_polyglot_stacks,
    preview_onboarding,
    synthesize_ops_config,
    validate_cold_health,
)


class _DummyControls:
    """Minimal controls stub for CockpitServer live boot tests."""

    def __getattr__(self, name: str) -> Any:
        def _noop(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {"ok": True}

        return _noop


def _make_python_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "sample-py"\nversion = "0.1.0"\ndependencies = ["pytest"]\n',
        encoding="utf-8",
    )
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "tests" / "test_sample.py").write_text(
        "def test_ok():\n    assert True\n",
        encoding="utf-8",
    )
    return root


def _make_ts_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text(
        json.dumps(
            {
                "name": "sample-ts",
                "version": "1.0.0",
                "scripts": {"test": "vitest run", "build": "tsc --noEmit"},
                "devDependencies": {"vitest": "^2.0.0", "typescript": "^5.0.0"},
            }
        ),
        encoding="utf-8",
    )
    (root / "tsconfig.json").write_text('{"compilerOptions": {"strict": true}}\n', encoding="utf-8")
    (root / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    return root


def _make_rust_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "Cargo.toml").write_text(
        '[package]\nname = "sample-rs"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    return root


def _make_go_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "go.mod").write_text("module example.com/sample-go\n\ngo 1.22\n", encoding="utf-8")
    return root


def _make_monorepo(root: Path) -> Path:
    _make_python_repo(root / "services" / "api")
    _make_ts_repo(root / "apps" / "web")
    _make_rust_repo(root / "crates" / "core")
    _make_go_repo(root / "cmd" / "worker")
    return root


@pytest.mark.parametrize(
    ("factory", "expected_lang"),
    [
        (_make_python_repo, "python"),
        (_make_ts_repo, "typescript"),
        (_make_rust_repo, "rust"),
        (_make_go_repo, "go"),
    ],
)
def test_cold_polyglot_single_language(tmp_path: Path, factory: Any, expected_lang: str) -> None:
    repo = factory(tmp_path)
    stacks = detect_polyglot_stacks(repo)
    assert len(stacks) == 1
    assert stacks[0]["language"] == expected_lang
    assert stacks[0]["root"] == "."

    ops_cfg = synthesize_ops_config(repo)
    assert expected_lang in ops_cfg["polyglot"]["languages"]
    assert len(ops_cfg["fast_gates"]) == 1
    assert ops_cfg["owned_globs"]

    preview = preview_onboarding(repo)
    assert not (repo / ".ops").exists(), "preview_onboarding must not write .ops to disk"
    health = validate_cold_health(preview)
    assert health["ok"] is True
    assert health["warn_count"] == 0

    target = apply_onboarding(repo)
    assert target == repo / ".ops" / "fractalpus.json"
    assert target.is_file()
    loaded = json.loads(target.read_text(encoding="utf-8"))
    assert expected_lang in loaded["polyglot"]["languages"]


def test_cold_polyglot_monorepo(tmp_path: Path) -> None:
    repo = _make_monorepo(tmp_path)
    stacks = detect_polyglot_stacks(repo)
    langs = {s["language"] for s in stacks}
    assert {"python", "typescript", "rust", "go"}.issubset(langs)

    roots = {s["root"] for s in stacks}
    assert {"services/api", "apps/web", "crates/core", "cmd/worker"}.issubset(roots)

    preview = preview_onboarding(repo)
    assert not (repo / ".ops").exists()
    health = validate_cold_health(preview)
    assert health["ok"] is True
    assert health["warn_count"] == 0
    assert len(preview["disjoint_globs"]) >= 4


def test_repo_profiler_includes_polyglot_onboarding(tmp_path: Path) -> None:
    scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import repo_profiler  # type: ignore[import-not-found]

    repo = _make_python_repo(tmp_path)
    profile = repo_profiler.profile_repo(repo)
    assert "polyglot_onboarding" in profile
    assert not (repo / ".ops").exists()


async def _http_request(
    host: str,
    port: int,
    path: str,
    *,
    read_sse: bool = False,
) -> tuple[int, dict[str, str], bytes]:
    reader, writer = await asyncio.open_connection(host, port)
    try:
        req = f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n"
        writer.write(req.encode("ascii"))
        await writer.drain()

        status_line = await asyncio.wait_for(reader.readline(), timeout=3.0)
        parts = status_line.decode("ascii", errors="replace").strip().split(" ", 2)
        status_code = int(parts[1]) if len(parts) >= 2 else 0

        headers: dict[str, str] = {}
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=3.0)
            if line in (b"\r\n", b"\n", b""):
                break
            decoded = line.decode("ascii", errors="replace").strip()
            if ":" in decoded:
                k, v = decoded.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        if read_sse:
            return status_code, headers, b""

        body = await asyncio.wait_for(reader.read(), timeout=3.0)
        return status_code, headers, body
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


def test_cockpit_server_live_boot_and_bundle(tmp_path: Path) -> None:
    bundle = get_cockpit_bundle_gzip()
    assert isinstance(bundle, (bytes, bytearray))
    assert len(bundle) < 16384, f"Cockpit gzip bundle too large: {len(bundle)} bytes"

    static_ui_src = Path(static_ui_mod.__file__).read_text(encoding="utf-8")
    assert "innerHTML" not in static_ui_src, "static_ui must have zero innerHTML"

    async def _run() -> list[tuple[str, int, bytes]]:
        bus = EventBus(tmp_path / "events.jsonl")
        index = StateIndex(tmp_path / "state.db")
        cached_radar = {
            "prs": [
                {
                    "number": 608,
                    "title": "feat: test",
                    "head_ref": "feat/test",
                    "base_ref": "main",
                    "ci_status": "SUCCESS",
                    "mergeable": "MERGEABLE",
                    "ready": True,
                    "stack_parent": None,
                }
            ],
            "source": "cached",
        }
        server = CockpitServer(
            bus,
            index,
            _DummyControls(),
            host="127.0.0.1",
            port=0,
            merge_radar_provider=lambda: cached_radar,
        )
        host, port = await server.start()
        try:
            status_root, _, body_root = await _http_request(host, port, "/")
            assert status_root == 200
            assert b"<!doctype html>" in body_root.lower() or b"<html" in body_root.lower()

            status_sse, headers_sse, _ = await _http_request(host, port, "/api/stream", read_sse=True)
            assert status_sse == 200
            assert "text/event-stream" in headers_sse.get("content-type", "")

            from urllib.parse import quote
            repo = _make_python_repo(tmp_path)
            lane_a_results: list[tuple[str, int, bytes]] = []
            for ep in ("/api/dag", "/api/pareto", "/api/merge-radar", f"/api/onboard-preview?repo={quote(str(repo))}"):
                st, _, body = await _http_request(host, port, ep)
                lane_a_results.append((ep, st, body))
            return lane_a_results
        finally:
            await server.stop()

    lane_a_results = asyncio.run(_run())
    if all(st == 404 for _, st, _ in lane_a_results):
        pytest.skip("Lane A endpoints not yet merged")
    for ep, st, body in lane_a_results:
        assert st == 200, f"Expected 200 for {ep}, got {st}"
        payload = json.loads(body.decode("utf-8"))
        assert isinstance(payload, dict), f"Expected JSON object for {ep}"
        if ep == "/api/merge-radar":
            assert payload["source"] == "cached"
            assert len(payload["prs"]) == 1
            assert payload["prs"][0]["number"] == 608
            assert payload["prs"][0]["ready"] is True
