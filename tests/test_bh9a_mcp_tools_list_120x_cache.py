"""Tests for BH-9A (#9526): SHA-384-invalidated MCP tools/list cold-start cache."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from fractalpus.mcp_server import discovery

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_py(code: str, *, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )


def test_atomic_bom_free_utf8_json_cache_write(tmp_path: Path) -> None:
    d1 = tmp_path / "pkg"
    d1.mkdir()
    (d1 / "alpha.py").write_text("VALUE = 1\n", encoding="utf-8")

    fp = discovery.compute_discovery_fingerprint((d1,))
    cache_path = tmp_path / ".ops" / "mcp_tools_schema_cache.json"
    payload = {"tools": [], "organ_names": ["do"]}

    assert discovery.save_schema_cache(cache_path, fp, payload) is True
    raw = cache_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    parsed = json.loads(raw.decode("utf-8"))
    assert parsed["payload"] == payload
    assert discovery.load_schema_cache(cache_path, fp) == payload

    # BOM-prefixed cache files must be rejected fail-open.
    cache_path.write_bytes(b"\xef\xbb\xbf" + raw)
    assert discovery.load_schema_cache(cache_path, fp) is None


def test_sha384_invalidation_same_mtime_same_size_add_remove(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "pkg"
    pkg_dir.mkdir()
    target = pkg_dir / "mod_a.py"
    target.write_text("VALUE = 'a'\n", encoding="utf-8")

    fp_initial = discovery.compute_discovery_fingerprint((pkg_dir,))
    cache_path = tmp_path / ".ops" / "mcp_tools_schema_cache.json"
    payload = {"tools": [{"name": "demo"}], "organ_names": ["do"]}
    assert discovery.save_schema_cache(cache_path, fp_initial, payload) is True
    assert discovery.load_schema_cache(cache_path, fp_initial) == payload

    # Same-size edit preserving exact mtime_ns and atime_ns must invalidate via SHA-384.
    orig_stat = target.stat()
    target.write_text("VALUE = 'b'\n", encoding="utf-8")
    os.utime(target, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
    new_stat = target.stat()
    assert new_stat.st_size == orig_stat.st_size
    assert new_stat.st_mtime_ns == orig_stat.st_mtime_ns

    fp_edited = discovery.compute_discovery_fingerprint((pkg_dir,))
    assert fp_edited["tree_sha384"] != fp_initial["tree_sha384"]
    assert discovery.load_schema_cache(cache_path, fp_edited) is None

    # Save at edited state, then add a new file.
    assert discovery.save_schema_cache(cache_path, fp_edited, payload) is True
    added = pkg_dir / "mod_b.py"
    added.write_text("EXTRA = True\n", encoding="utf-8")
    fp_added = discovery.compute_discovery_fingerprint((pkg_dir,))
    assert fp_added["file_count"] == fp_edited["file_count"] + 1
    assert fp_added["tree_sha384"] != fp_edited["tree_sha384"]
    assert discovery.load_schema_cache(cache_path, fp_added) is None

    # Save at added state, then remove the file.
    assert discovery.save_schema_cache(cache_path, fp_added, payload) is True
    added.unlink()
    fp_removed = discovery.compute_discovery_fingerprint((pkg_dir,))
    assert fp_removed["file_count"] == fp_edited["file_count"]
    assert fp_removed["tree_sha384"] != fp_added["tree_sha384"]
    assert discovery.load_schema_cache(cache_path, fp_removed) is None


def test_discover_tool_modules_skips_non_auto_register_files(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "custom_mcp"
    pkg_dir.mkdir()
    (pkg_dir / "noisy_helper.py").write_text(
        "raise RuntimeError('should never be imported')\n",
        encoding="utf-8",
    )
    (pkg_dir / "opted_in_tool.py").write_text(
        "MCP_AUTO_REGISTER = True\n"
        "def register_opted_tools():\n"
        "    return ['demo_tool']\n",
        encoding="utf-8",
    )

    errors: list[dict[str, str]] = []
    registered = discovery.discover_tool_modules(package_dir=pkg_dir, record_errors=errors)
    assert registered == ["opted_in_tool"]
    assert errors == []


def test_cached_cold_start_speed_no_heavy_imports_and_exact_parity(tmp_path: Path) -> None:
    cache_root = tmp_path / "isolated_repo"
    (cache_root / ".ops").mkdir(parents=True)

    # 1. Warm cache in a fresh subprocess (real discovery, uncached).
    warm_code = (
        "import json; from pathlib import Path; "
        "from fractalpus.mcp_server import tools; "
        f"res = tools.list_tools(stage=0, repo_root=Path({str(cache_root)!r})); "
        "print(json.dumps(res, sort_keys=True))"
    )
    warm_proc = _run_py(warm_code)
    uncached_tools = json.loads(warm_proc.stdout)
    assert len(uncached_tools) > 10

    cache_file = cache_root / ".ops" / "mcp_tools_schema_cache.json"
    assert cache_file.is_file()
    assert not cache_file.read_bytes().startswith(b"\xef\xbb\xbf")

    # 2. Cold-start cache HIT in a fresh subprocess.
    hit_code = (
        "import json, sys, time; from pathlib import Path; "
        "t_import0 = time.perf_counter(); "
        "from fractalpus.mcp_server import tools; "
        "t0 = time.perf_counter(); "
        f"res = tools.list_tools(stage=0, repo_root=Path({str(cache_root)!r})); "
        "elapsed_ms = (time.perf_counter() - t0) * 1000.0; "
        "total_ms = (time.perf_counter() - t_import0) * 1000.0; "
        "heavy = ["
        "'fractalpus.mcp_server.ghost_hands_tools', "
        "'fractalpus.mcp_server.gen3_organs.do_organ'"
        "]; "
        "loaded_heavy = [m for m in heavy if m in sys.modules]; "
        "print(json.dumps({'elapsed_ms': elapsed_ms, 'total_ms': total_ms, 'loaded_heavy': loaded_heavy, 'tools': res}, sort_keys=True))"
    )
    hit_proc = _run_py(hit_code)
    hit_data = json.loads(hit_proc.stdout)

    assert hit_data["loaded_heavy"] == []
    assert hit_data["elapsed_ms"] < 200.0, f"Expected <200ms cached cold start, got {hit_data['elapsed_ms']:.1f}ms"
    assert hit_data["tools"] == uncached_tools

    # Verify fractalpus_do organ description is enriched identically.
    uncached_do = next(t for t in uncached_tools if t["name"] == "fractalpus_do")
    cached_do = next(t for t in hit_data["tools"] if t["name"] == "fractalpus_do")
    assert cached_do["inputSchema"]["properties"]["organ"]["description"] == (
        uncached_do["inputSchema"]["properties"]["organ"]["description"]
    )
    assert "Discovered organs:" in cached_do["inputSchema"]["properties"]["organ"]["description"]


def test_lazy_proxy_stage_filtering_and_real_invocation(tmp_path: Path) -> None:
    cache_root = tmp_path / "lazy_repo"
    (cache_root / ".ops").mkdir(parents=True)

    # Warm the isolated cache first.
    _run_py(
        "from pathlib import Path; from fractalpus.mcp_server import tools; "
        f"tools.list_tools(stage=0, repo_root=Path({str(cache_root)!r}))"
    )

    # Verify stage=2 filtering, manual tool preservation, and lazy call_tool() trigger.
    lazy_code = (
        "import json\n"
        "from pathlib import Path\n"
        "from fractalpus.mcp_server import tools\n"
        "@tools.register_mcp_tool(name='manual_custom_tool', description='custom', read_only=True, tags=('status',))\n"
        "def _manual(args, repo_root):\n"
        "    return {'ok': True, 'source': 'manual'}\n"
        f"root = Path({str(cache_root)!r})\n"
        "stage0 = tools.list_tools(stage=0, repo_root=root)\n"
        "stage2 = tools.list_tools(stage=2, repo_root=root)\n"
        "assert tools._DEFAULT_TOOLS_BOOTSTRAPPED is False\n"
        "assert 'manual_custom_tool' in [t['name'] for t in stage0]\n"
        "assert 'manual_custom_tool' in [t['name'] for t in stage2]\n"
        "assert len(stage2) < len(stage0)\n"
        "manual_res = tools.call_tool('manual_custom_tool', {}, repo_root=root)\n"
        "assert tools._DEFAULT_TOOLS_BOOTSTRAPPED is True\n"
        "assert manual_res == {'ok': True, 'source': 'manual'}\n"
        "spec = tools.get_tool('bus_directory')\n"
        "assert spec is not None and 'bus_directory' not in tools._LAZY_PROXY_NAMES\n"
        "print(json.dumps({'stage0': len(stage0), 'stage2': len(stage2), 'ok': True}))\n"
    )
    proc = _run_py(lazy_code)
    result = json.loads(proc.stdout)
    assert result["ok"] is True
    assert result["stage2"] < result["stage0"]


def test_get_cached_organ_names_avoids_import_on_hit(tmp_path: Path) -> None:
    cache_root = tmp_path / "organ_repo"
    (cache_root / ".ops").mkdir(parents=True)

    _run_py(
        "from pathlib import Path; from fractalpus.mcp_server import tools; "
        f"tools.list_tools(stage=0, repo_root=Path({str(cache_root)!r}))"
    )

    code = (
        "import json, sys; from pathlib import Path; "
        "from fractalpus.mcp_server import discovery; "
        f"names = discovery.get_cached_organ_names(repo_root=Path({str(cache_root)!r})); "
        "print(json.dumps({'names': names, 'imported': 'fractalpus.mcp_server.gen3_organs.do_organ' in sys.modules}))"
    )
    proc = _run_py(code)
    data = json.loads(proc.stdout)
    assert data["imported"] is False
    assert isinstance(data["names"], list)
    assert len(data["names"]) > 0
