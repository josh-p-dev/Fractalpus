"""Unit tests for scripts/cul_research_scout.py."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parent.parent / "scripts" / "cul_research_scout.py"

REQUIRED_CAPSULE_KEYS = {
    "url",
    "final_url",
    "title",
    "headings",
    "text_blocks",
    "code_blocks",
    "links",
    "console_errors",
    "elapsed_ms",
    "error",
    "block_reason",
}


def _load_module():
    spec = importlib.util.spec_from_file_location("cul_research_scout", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_no_multitab_bench_or_unused_cdp_command():
    source = MODULE_PATH.read_text(encoding="utf-8")
    assert "cul_cdp_multitab_bench" not in source
    assert "CDPCommand" not in source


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
        assert capsule["block_reason"] is None


def test_max_concurrency_clamped_to_hard_cap():
    mod = _load_module()
    assert mod.HARD_CAP_TABS is None
    assert mod._clamp_max_concurrency(99) == 99
    assert mod._clamp_max_concurrency(0) == 1

    urls = [f"https://h{i}.example/p" for i in range(20)]
    transport = mod.MockScoutCDPTransport(delay_s=0.03)
    result = mod.scout_urls(
        urls,
        mode="mock",
        max_concurrency=99,
        mock_transport=transport,
    )
    assert result["urls_requested"] == 20
    assert result["urls_succeeded"] == 20
    assert transport.max_in_flight > 16

    adaptive_transport = mod.MockScoutCDPTransport(delay_s=0.02)
    adaptive = mod.scout_urls(
        urls,
        mode="mock",
        max_concurrency=None,
        mock_transport=adaptive_transport,
    )
    assert adaptive["urls_requested"] == 20
    assert adaptive["urls_succeeded"] == 20
    assert adaptive_transport.max_in_flight >= 1


def test_per_host_semaphore_caps_same_host_concurrency():
    mod = _load_module()
    urls = [f"https://same.example/{i}" for i in range(4)]
    transport = mod.MockScoutCDPTransport(delay_s=0.04)
    result = mod.scout_urls(
        urls,
        mode="mock",
        max_concurrency=8,
        mock_transport=transport,
    )
    assert result["urls_succeeded"] == 4
    assert transport.host_max_in_flight.get("same.example", 0) <= mod.MAX_CONCURRENCY_PER_HOST


def test_ssrf_urls_blocked_without_calling_transport():
    mod = _load_module()
    urls = [
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
        "http://127.0.0.1:8080/admin",
        "http://localhost/secret",
    ]
    transport = mod.MockScoutCDPTransport()
    result = mod.scout_urls(
        urls,
        mode="mock",
        max_concurrency=4,
        mock_transport=transport,
    )

    assert transport.total_sent == 0
    assert result["urls_requested"] == 4
    assert result["urls_succeeded"] == 0
    assert result["urls_failed"] == 4
    for capsule in result["capsules"]:
        assert capsule["block_reason"] == "BLOCKED_SSRF"
        assert capsule["error"] is not None
        assert "BLOCKED_SSRF" in capsule["error"]


def test_robots_disallow_blocks_url():
    mod = _load_module()
    transport = mod.MockScoutCDPTransport()

    def _disallow_robots(_robots_url: str) -> tuple[int, str]:
        return 200, "User-agent: *\nDisallow: /private/\n"

    result = mod.scout_urls(
        ["https://docs.example/private/secret", "https://docs.example/public/ok"],
        mode="mock",
        strict_robots=True,
        robots_fetcher=_disallow_robots,
        mock_transport=transport,
    )

    by_url = {c["url"]: c for c in result["capsules"]}
    assert by_url["https://docs.example/private/secret"]["block_reason"] == "BLOCKED_ROBOTS"
    assert "BLOCKED_ROBOTS" in (by_url["https://docs.example/private/secret"]["error"] or "")
    assert by_url["https://docs.example/public/ok"]["error"] is None
    assert by_url["https://docs.example/public/ok"]["block_reason"] is None


def test_captcha_and_auth_detection_fail_closed():
    mod = _load_module()
    fixtures = {
        "https://captcha.example/page": {
            "title": "Just a moment...",
            "headings": ["Checking your browser"],
            "text_blocks": ["Verify you are human to continue."],
            "code_blocks": ["secret-should-be-cleared"],
            "links": [{"text": "next", "href": "https://captcha.example/next"}],
            "console_errors": [],
        },
        "https://auth.example/page": {
            "title": "Sign in",
            "headings": ["Login"],
            "text_blocks": ["Sign in to continue to the dashboard."],
            "code_blocks": ["secret-should-be-cleared"],
            "links": [],
            "console_errors": [],
        },
    }
    result = mod.scout_urls(
        ["https://captcha.example/page", "https://auth.example/page"],
        mode="mock",
        mock_transport=mod.MockScoutCDPTransport(fixtures=fixtures),
    )

    by_url = {c["url"]: c for c in result["capsules"]}
    cap = by_url["https://captcha.example/page"]
    assert cap["block_reason"] == "BLOCKED_BY_CAPTCHA"
    assert "BLOCKED_BY_CAPTCHA" in (cap["error"] or "")
    assert cap["text_blocks"] == []
    assert cap["code_blocks"] == []

    auth = by_url["https://auth.example/page"]
    assert auth["block_reason"] == "AUTH_REQUIRED"
    assert "AUTH_REQUIRED" in (auth["error"] or "")
    assert auth["text_blocks"] == []
    assert auth["code_blocks"] == []


def test_normalize_capsule_strips_zero_width_and_caps_chars():
    mod = _load_module()
    raw_zw = {
        "title": "Hello\u200bWorld\ufeff",
        "headings": ["A" * 5000],
        "text_blocks": ["B" * 5000],
        "code_blocks": ["code\u200d\u2060block"],
        "links": [{"text": "x\u200c", "href": "https://a.example"}],
        "console_errors": ["err\u200b"],
    }
    capsule = mod._normalize_capsule("https://a.example", raw_zw)
    assert capsule["title"] == "HelloWorld"
    assert len(capsule["headings"][0]) == mod.MAX_BLOCK_CHARS
    assert len(capsule["text_blocks"][0]) == mod.MAX_BLOCK_CHARS
    assert capsule["code_blocks"] == ["codeblock"]
    assert capsule["links"] == [{"text": "x", "href": "https://a.example"}]
    assert capsule["console_errors"] == ["err"]

    raw_budget = {
        "title": "Budget",
        "headings": ["H" * 5000],
        "text_blocks": ["B" * 5000 for _ in range(25)],
        "code_blocks": ["should_be_trimmed_by_budget"],
    }
    budgeted = mod._normalize_capsule("https://a.example", raw_budget)
    total_chars = (
        len(budgeted["title"])
        + sum(len(x) for x in budgeted["headings"])
        + sum(len(x) for x in budgeted["text_blocks"])
        + sum(len(x) for x in budgeted["code_blocks"])
    )
    assert total_chars <= mod.MAX_PAGE_CHARS
    assert budgeted["code_blocks"] == []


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
            "--no-strict-robots",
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
    assert len({k1, k2, k3}) == 3
    # Schema v2 keys are hermetic across hosts: non-semantic knobs are ignored.
    assert k1 == k4 == k5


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
