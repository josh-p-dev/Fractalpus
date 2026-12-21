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
