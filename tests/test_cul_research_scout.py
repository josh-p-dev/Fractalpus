"""Unit tests for scripts/cul_research_scout.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parent.parent / "scripts" / "cul_research_scout.py"

REQUIRED_CAPSULE_KEYS = {
    "url",
    "title",
    "headings",
    "text_blocks",
    "code_blocks",
    "links",
    "console_errors",
    "elapsed_ms",
    "error",
}


def _load_module():
    spec = importlib.util.spec_from_file_location("cul_research_scout", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_mock_concurrent_multitab_fetch():
    mod = _load_module()
    urls = [
        "https://a.example/1",
        "https://b.example/2",
        "https://c.example/3",
        "https://d.example/4",
    ]
    transport = mod.MockScoutCDPTransport(delay_s=0.02)
    result = mod.scout_urls(
        urls,
        mode="mock",
        max_concurrency=4,
        mock_transport=transport,
    )

    assert result["honesty_label"] == "unit_verified"
    assert result["mode"] == "mock"
    assert result["urls_requested"] == 4
    assert result["urls_succeeded"] == 4
    assert result["urls_failed"] == 0
    assert transport.max_in_flight >= 2

    capsules = result["capsules"]
    assert len(capsules) == 4
    for capsule in capsules:
        assert REQUIRED_CAPSULE_KEYS.issubset(capsule.keys())
        assert capsule["error"] is None


def test_deterministic_json_output():
    mod = _load_module()
    urls = [
        "https://a.example/alpha",
        "https://b.example/beta",
    ]
    fixtures = {
        "https://a.example/alpha": {
            "title": "Alpha",
            "headings": ["H1"],
            "text_blocks": ["hello"],
            "code_blocks": ["x = 1"],
            "links": ["https://a.example/next"],
            "console_errors": [],
        },
        "https://b.example/beta": {
            "title": "Beta",
            "headings": ["H2"],
            "text_blocks": ["world"],
            "code_blocks": [],
            "links": [],
            "console_errors": [],
        },
    }
    r1 = mod.scout_urls(
        urls,
        mode="mock",
        max_concurrency=2,
        mock_transport=mod.MockScoutCDPTransport(fixtures=fixtures),
    )
    r2 = mod.scout_urls(
        urls,
        mode="mock",
        max_concurrency=2,
        mock_transport=mod.MockScoutCDPTransport(fixtures=fixtures),
    )

    assert json.dumps(r1, sort_keys=True) == json.dumps(r2, sort_keys=True)


def test_error_isolation():
    mod = _load_module()
    urls = [
        "https://good.example/1",
        "https://bad.example/fail",
        "https://good.example/2",
    ]
    transport = mod.MockScoutCDPTransport(
        failing_urls={"https://bad.example/fail": "boom"}
    )
    result = mod.scout_urls(
        urls,
        mode="mock",
        max_concurrency=3,
        mock_transport=transport,
    )

    assert result["urls_requested"] == 3
    assert result["urls_succeeded"] == 2
    assert result["urls_failed"] == 1

    by_url = {c["url"]: c for c in result["capsules"]}
    assert "boom" in by_url["https://bad.example/fail"]["error"]
    assert by_url["https://good.example/1"]["error"] is None
    assert by_url["https://good.example/2"]["error"] is None


def test_cli_urls_and_out(tmp_path: Path):
    mod = _load_module()
    out_file = tmp_path / "scout_out.json"

    rc = mod.main(
        [
            "--urls",
            "https://a.example",
            "https://b.example",
            "--mode",
            "mock",
            "--out",
            str(out_file),
        ]
    )

    assert rc == 0
    assert out_file.is_file()
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["urls_requested"] == 2
    assert data["honesty_label"] == "unit_verified"


def test_cli_urls_file_list_and_dict(tmp_path: Path):
    mod = _load_module()

    list_file = tmp_path / "urls_list.json"
    list_file.write_text(json.dumps(["https://x.example"]), encoding="utf-8")
    list_out = tmp_path / "out_list.json"

    rc_list = mod.main(
        ["--urls-file", str(list_file), "--mode", "mock", "--out", str(list_out)]
    )
    assert rc_list == 0
    list_data = json.loads(list_out.read_text(encoding="utf-8"))
    assert list_data["urls_requested"] == 1
    assert [c["url"] for c in list_data["capsules"]] == ["https://x.example"]

    dict_file = tmp_path / "urls_dict.json"
    dict_file.write_text(
        json.dumps({"urls": ["https://y.example", "https://z.example"]}),
        encoding="utf-8",
    )
    dict_out = tmp_path / "out_dict.json"

    rc_dict = mod.main(
        ["--urls-file", str(dict_file), "--mode", "mock", "--out", str(dict_out)]
    )
    assert rc_dict == 0
    dict_data = json.loads(dict_out.read_text(encoding="utf-8"))
    assert dict_data["urls_requested"] == 2
    assert [c["url"] for c in dict_data["capsules"]] == [
        "https://y.example",
        "https://z.example",
    ]


def test_no_sys_path_mutation():
    before = list(sys.path)
    _load_module()
    after = list(sys.path)

    assert after == before
    source = MODULE_PATH.read_text(encoding="utf-8")
    assert "sys.path.insert" not in source
    assert "sys.path.append" not in source


def test_wait_for_dom_ready_before_capsule_eval():
    import asyncio

    mod = _load_module()

    class _FakeMgr:
        def __init__(self):
            self.calls = []
            self.states = [
                {"readyState": "complete", "href": "about:blank"},
                {"readyState": "loading", "href": "https://example.com/page"},
                {"readyState": "interactive", "href": "https://example.com/page"},
                {"readyState": "complete", "href": "https://example.com/page"},
            ]

        async def send_command(self, session_id, method, params, timeout=15.0):
            self.calls.append((method, params))
            if method == "Runtime.evaluate" and params.get("expression") == mod._DOM_READY_JS:
                state = self.states.pop(0)
                return {"result": {"result": {"type": "object", "value": state}}}
            if method == "Runtime.evaluate":
                return {
                    "result": {
                        "result": {
                            "type": "object",
                            "value": {
                                "title": "Loaded Page",
                                "headings": ["H1"],
                                "text_blocks": ["body"],
                                "code_blocks": [],
                                "links": [],
                                "console_errors": [],
                            },
                        }
                    }
                }
            return {"result": {}}

    mgr = _FakeMgr()
    capsule = asyncio.run(
        mod._scout_single_tab(
            mgr,
            "sid-1",
            "https://example.com/page",
            timeout_s=5.0,
            is_mock=False,
        )
    )

    assert capsule["error"] is None
    assert capsule["title"] == "Loaded Page"
    assert mgr.states == []
    eval_exprs = [p["expression"] for m, p in mgr.calls if m == "Runtime.evaluate"]
    assert eval_exprs[-1] == mod._CAPSULE_JS
    assert eval_exprs[:-1] == [mod._DOM_READY_JS] * 4


def test_cache_miss_then_hit_and_url_order_normalization(tmp_path: Path):
    mod = _load_module()
    cache_dir = tmp_path / "scout_cache"
    urls_a = ["https://b.example/2", "https://a.example/1"]
    urls_b = ["https://a.example/1", "https://b.example/2"]

    t1 = mod.MockScoutCDPTransport()
    r1 = mod.scout_urls(urls_a, mode="mock", cache_dir=cache_dir, mock_transport=t1)
    assert r1["cache_hit"] is False
    assert isinstance(r1["cache_key"], str) and len(r1["cache_key"]) == 64
    assert t1.total_sent > 0

    t2 = mod.MockScoutCDPTransport()
    r2 = mod.scout_urls(urls_b, mode="mock", cache_dir=cache_dir, mock_transport=t2)
    assert r2["cache_hit"] is True
    assert r2["cache_key"] == r1["cache_key"]
    assert t2.total_sent == 0
    assert r2["capsules"] == r1["capsules"]


def test_cache_different_inputs_different_hash():
    mod = _load_module()
    k1 = mod.compute_cache_key(["https://a.example"], mode="mock", timeout_s=15.0, max_concurrency=8)
    k2 = mod.compute_cache_key(["https://b.example"], mode="mock", timeout_s=15.0, max_concurrency=8)
    k3 = mod.compute_cache_key(["https://a.example"], mode="live", timeout_s=15.0, max_concurrency=8)
    k4 = mod.compute_cache_key(["https://a.example"], mode="mock", timeout_s=30.0, max_concurrency=8)
    k5 = mod.compute_cache_key(["https://a.example"], mode="mock", timeout_s=15.0, max_concurrency=4)
    assert len({k1, k2, k3, k4, k5}) == 5


def test_cache_ttl_expiry(tmp_path: Path):
    mod = _load_module()
    cache_dir = tmp_path / "ttl_cache"
    urls = ["https://ttl.example/page"]
    key = mod.compute_cache_key(urls, mode="mock", browser_path="", timeout_s=15.0, max_concurrency=8)
    mod.write_cache(cache_dir, key, {"tool": "cul_research_scout", "capsules": []}, now=1000.0)

    assert mod.read_cache(cache_dir, key, ttl_s=60.0, now=1050.0) is not None
    assert mod.read_cache(cache_dir, key, ttl_s=60.0, now=1061.0) is None
    assert mod.read_cache(cache_dir, key, ttl_s=0.0, now=1001.0) is None


def test_cache_corrupt_entry_recovery(tmp_path: Path):
    mod = _load_module()
    cache_dir = tmp_path / "corrupt_cache"
    cache_dir.mkdir()
    urls = ["https://corrupt.example/page"]
    key = mod.compute_cache_key(urls, mode="mock", browser_path="", timeout_s=15.0, max_concurrency=8)
    corrupt_file = cache_dir / f"{key}.json"
    corrupt_file.write_text("{not valid json", encoding="utf-8")

    t = mod.MockScoutCDPTransport()
    res = mod.scout_urls(urls, mode="mock", cache_dir=cache_dir, mock_transport=t)
    assert res["cache_hit"] is False
    assert res["cache_key"] == key
    assert t.total_sent > 0
    assert mod.read_cache(cache_dir, key, ttl_s=3600.0) is not None


def test_cache_no_cache_bypass(tmp_path: Path):
    mod = _load_module()
    cache_dir = tmp_path / "bypass_cache"
    urls = ["https://bypass.example/page"]

    t1 = mod.MockScoutCDPTransport()
    r1 = mod.scout_urls(urls, mode="mock", cache_dir=cache_dir, mock_transport=t1)
    assert r1["cache_hit"] is False

    t2 = mod.MockScoutCDPTransport()
    r2 = mod.scout_urls(urls, mode="mock", cache_dir=cache_dir, no_cache=True, mock_transport=t2)
    assert "cache_hit" not in r2
    assert t2.total_sent > 0


def test_cli_cache_flags(tmp_path: Path):
    mod = _load_module()
    cache_dir = tmp_path / "cli_cache"
    out1 = tmp_path / "out1.json"
    out2 = tmp_path / "out2.json"
    out3 = tmp_path / "out3.json"

    assert mod.main(["--urls", "https://cli.example", "--mode", "mock", "--cache-dir", str(cache_dir), "--cache-ttl", "120", "--out", str(out1)]) == 0
    d1 = json.loads(out1.read_text(encoding="utf-8"))
    assert d1["cache_hit"] is False

    assert mod.main(["--urls", "https://cli.example", "--mode", "mock", "--cache-dir", str(cache_dir), "--cache-ttl", "120", "--out", str(out2)]) == 0
    d2 = json.loads(out2.read_text(encoding="utf-8"))
    assert d2["cache_hit"] is True
    assert d2["cache_key"] == d1["cache_key"]

    assert mod.main(["--urls", "https://cli.example", "--mode", "mock", "--cache-dir", str(cache_dir), "--no-cache", "--out", str(out3)]) == 0
    d3 = json.loads(out3.read_text(encoding="utf-8"))
    assert "cache_hit" not in d3
