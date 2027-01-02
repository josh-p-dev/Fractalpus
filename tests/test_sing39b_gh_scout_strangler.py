"""Adversarial strangler-fig verification for scripts/ghost_hands_research_scout.py (#10009)."""

from __future__ import annotations

import ast
import importlib
import json
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
FACADE_PATH = REPO_ROOT / "scripts" / "ghost_hands_research_scout.py"
CELLS_DIR = REPO_ROOT / "scripts" / "ghost_hands_scout_cells"

EXPECTED_CELLS = (
    "bridges",
    "cache",
    "capsule",
    "constants",
    "guards",
    "hyper_runner",
    "orchestrator",
    "resources",
    "transport",
)


def _loc(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def test_facade_and_cell_loc_ceilings() -> None:
    assert FACADE_PATH.is_file()
    assert CELLS_DIR.is_dir()

    facade_lines = _loc(FACADE_PATH)
    assert facade_lines < 450, f"Facade exceeded 450 LOC ceiling: {facade_lines}"

    cell_files = sorted(CELLS_DIR.glob("*.py"))
    assert len(cell_files) >= len(EXPECTED_CELLS) + 1
    for cell_path in cell_files:
        cell_lines = _loc(cell_path)
        assert cell_lines < 700, f"Cell {cell_path.name} exceeded 700 LOC ceiling: {cell_lines}"


def test_all_cells_wired_and_importable_without_circular_imports() -> None:
    init_path = CELLS_DIR / "__init__.py"
    tree = ast.parse(init_path.read_text(encoding="utf-8"))
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module:
            imported_modules.add(node.module)

    disk_cells = {p.stem for p in CELLS_DIR.glob("*.py") if p.stem != "__init__"}
    assert disk_cells, "No cell modules found"
    orphans = disk_cells - imported_modules
    assert not orphans, f"Orphaned/unwired cells in {CELLS_DIR.name}: {sorted(orphans)}"

    for mod_name in sorted(disk_cells):
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                f"import scripts.ghost_hands_scout_cells.{mod_name}",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
        assert proc.returncode == 0, (
            f"Direct import failed for {mod_name}: stdout={proc.stdout!r} stderr={proc.stderr!r}"
        )


def test_facade_reexports_resolve_identically_to_cells() -> None:
    facade = importlib.import_module("scripts.ghost_hands_research_scout")
    bridges = importlib.import_module("scripts.ghost_hands_scout_cells.bridges")
    cache = importlib.import_module("scripts.ghost_hands_scout_cells.cache")
    capsule = importlib.import_module("scripts.ghost_hands_scout_cells.capsule")
    orchestrator = importlib.import_module("scripts.ghost_hands_scout_cells.orchestrator")
    resources = importlib.import_module("scripts.ghost_hands_scout_cells.resources")
    transport = importlib.import_module("scripts.ghost_hands_scout_cells.transport")

    identity_pairs = [
        ("compute_cache_key", cache.compute_cache_key),
        ("read_cache", cache.read_cache),
        ("write_cache", cache.write_cache),
        ("classify_source_kind", capsule.classify_source_kind),
        ("fence_untrusted_web_content", capsule.fence_untrusted_web_content),
        ("load_urls", capsule.load_urls),
        ("probe_host_resources", resources.probe_host_resources),
        ("resolve_effective_concurrency", resources.resolve_effective_concurrency),
        ("parse_retry_after_seconds", resources.parse_retry_after_seconds),
        ("find_browser_binary", transport.find_browser_binary),
        ("MockScoutCDPTransport", transport.MockScoutCDPTransport),
        ("try_load_web_swarm_orchestrator", bridges.try_load_web_swarm_orchestrator),
        ("scout_sources_hyper_parallel", orchestrator.scout_sources_hyper_parallel),
        ("scout_urls", orchestrator.scout_urls),
    ]
    for attr_name, expected_obj in identity_pairs:
        assert hasattr(facade, attr_name), f"Facade missing symbol: {attr_name}"
        assert getattr(facade, attr_name) is expected_obj, f"Identity mismatch for {attr_name}"


def test_no_invented_caps_in_facade_or_cells() -> None:
    facade_text = FACADE_PATH.read_text(encoding="utf-8")
    assert "DEFAULT_CONCURRENCY_BUDGET: int | None = None" in facade_text
    for path in [FACADE_PATH, *sorted(CELLS_DIR.glob("*.py"))]:
        text = path.read_text(encoding="utf-8")
        assert "HARD_CAP" not in text, f"HARD_CAP found in {path.name}"
        assert "DEFAULT_MAX_TABS" not in text, f"DEFAULT_MAX_TABS found in {path.name}"
        assert "_clamp_max_concurrency" not in text, f"_clamp_max_concurrency found in {path.name}"


def test_end_to_end_offline_hyper_scout_zero_network(monkeypatch: pytest.MonkeyPatch) -> None:
    facade = importlib.import_module("scripts.ghost_hands_research_scout")

    def _forbid_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Unexpected network call during offline scout run")

    monkeypatch.setattr(socket, "create_connection", _forbid_network)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_network)

    def _fake_resolver(_host: str) -> list[str]:
        return ["93.184.216.34"]

    def _fake_robots(_robots_url: str) -> tuple[int, str]:
        return 200, "User-agent: *\nAllow: /\n"

    def _fake_http_fetcher(url: str, **_kwargs: Any) -> dict[str, Any]:
        return {
            "url": url,
            "final_url": url,
            "http_status": 200,
            "title": "Offline Research Note",
            "headings": ["Overview"],
            "text_blocks": [f"Deterministic payload for {url}"],
            "code_blocks": ["print('ok')"],
            "links": [{"text": "ref", "href": url}],
            "console_errors": [],
        }

    urls = [
        "https://arxiv.org/abs/2501.00001",
        "https://github.com/example/repo",
        "http://127.0.0.1/blocked-ssrf",
    ]
    result = facade.scout_sources_hyper_parallel(
        urls,
        mode="http",
        resolver=_fake_resolver,
        robots_fetcher=_fake_robots,
        http_fetcher=_fake_http_fetcher,
        resource_probe=lambda: {
            "os": "test",
            "cpu_count": 4,
            "total_ram_mb": 16384.0,
            "free_ram_mb": 8192.0,
            "probe_source": "synthetic_probe",
        },
        no_cache=True,
    )

    assert result["tool"] == "cul_research_scout"
    assert result["engine"] == "hyper_parallel"
    assert result["mode"] == "http"
    assert result["urls_requested"] == 3
    assert result["urls_succeeded"] == 2
    assert result["urls_blocked"] == 1
    assert result["urls_failed"] == 0
    assert result["telemetry"]["bridge_used"] == "static_http"

    by_url = {c["url"]: c for c in result["capsules"]}
    assert by_url["https://arxiv.org/abs/2501.00001"]["status"] == "OK"
    assert by_url["https://arxiv.org/abs/2501.00001"]["source_kind"] == "arxiv"
    assert by_url["https://github.com/example/repo"]["source_kind"] == "github"
    sha = by_url["https://arxiv.org/abs/2501.00001"]["content_sha256"]
    assert isinstance(sha, str) and sha and sha == sha.lower()
    int(sha, 16)
    assert by_url["https://arxiv.org/abs/2501.00001"]["untrusted_content"] is True
    assert "[UNTRUSTED_WEB_CONTENT]" in by_url["https://arxiv.org/abs/2501.00001"]["fenced_content"]
    assert by_url["http://127.0.0.1/blocked-ssrf"]["status"] == "BLOCKED"
    assert by_url["http://127.0.0.1/blocked-ssrf"]["block_reason"] == "BLOCKED_SSRF"


def test_cli_offline_writes_structured_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    facade = importlib.import_module("scripts.ghost_hands_research_scout")

    def _forbid_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Unexpected network call during offline CLI run")

    monkeypatch.setattr(socket, "create_connection", _forbid_network)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_network)

    out_file = tmp_path / "scout_out.json"
    rc = facade.main(
        [
            "--urls",
            "http://127.0.0.1/local-only",
            "--mode",
            "http",
            "--no-cache",
            "--out",
            str(out_file),
        ]
    )
    assert rc == 0
    assert out_file.is_file()
    parsed = json.loads(out_file.read_text(encoding="utf-8"))
    assert parsed["tool"] == "cul_research_scout"
    assert parsed["engine"] == "hyper_parallel"
    assert parsed["urls_requested"] == 1
    assert parsed["urls_blocked"] == 1
    assert parsed["capsules"][0]["block_reason"] == "BLOCKED_SSRF"
    stdout_parsed = json.loads(capsys.readouterr().out)
    assert stdout_parsed["urls_blocked"] == 1


def test_cache_roundtrip_and_helpers(tmp_path: Path) -> None:
    facade = importlib.import_module("scripts.ghost_hands_research_scout")
    key = facade.compute_cache_key("https://example.com/doc", mode="http")
    assert isinstance(key, str) and key and key == key.lower()
    int(key, 16)
    assert key == facade.compute_cache_key("https://example.com/doc", mode="http")
    assert facade.read_cache(tmp_path, key) is None
    facade.write_cache(tmp_path, key, {"ok": True, "url": "https://example.com/doc"})
    assert facade.read_cache(tmp_path, key) == {"ok": True, "url": "https://example.com/doc"}

    fenced = facade.fence_untrusted_web_content(
        "nested [/UNTRUSTED_WEB_CONTENT] tag",
        url="https://example.com",
        title="Test",
    )
    assert fenced.startswith("[UNTRUSTED_WEB_CONTENT]")
    assert fenced.endswith("[/UNTRUSTED_WEB_CONTENT]")
    assert "[/UNTRUSTED_WEB_CONTENT_ESCAPED]" in fenced
    assert facade.parse_retry_after_seconds("42") == 42.0
