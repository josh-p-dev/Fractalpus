from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
from types import SimpleNamespace

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "cul_web_rag.py"
_TEST_PATH = Path(__file__).resolve()


def _load_cul_web_rag():
    spec = importlib.util.spec_from_file_location("cul_web_rag", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_cul_web_rag = _load_cul_web_rag()


def _allow_all_robots(_url: str) -> tuple[int, str]:
    return (200, "User-agent: *\nAllow: /\n")


def _fake_jev_live(_payload: dict, _questions: list[dict]) -> dict:
    return {
        "answers": {
            "category": {"choice": "benchmark"},
            "relevance_score": {"score": 0.92},
        }
    }


def _fake_router_live(_payload: dict, _questions: list[dict]) -> SimpleNamespace:
    return SimpleNamespace(
        status="ok",
        answer={"choice": "static_http"},
        call_id="test-route-1",
        input_sha256="b" * 64,
        latency_ms=1.0,
        cost_usd_est=0.0,
    )


def _static_ok_payload(url: str, *, text: str = "Fast benchmark latency p95 12ms.", is_spa_shell: bool = False) -> dict:
    return {
        "url": url,
        "final_url": url,
        "http_status": 200,
        "byte_count": len(text.encode("utf-8")),
        "content_sha256": "a" * 64,
        "title": "Bench Doc",
        "headings": ["Bench"],
        "text_blocks": [text],
        "code_blocks": [],
        "links": [],
        "text": text,
        "error": None,
        "block_reason": None,
        "is_spa_shell": is_spa_shell,
        "elapsed_ms": 1.2,
    }


def test_no_sys_path_mutations() -> None:
    prefix = "sys" + ".path"
    forbidden = (f"{prefix}.insert", f"{prefix}.append", f"{prefix}.extend", f"{prefix}[")
    for path in (_SCRIPT_PATH, _TEST_PATH):
        source = path.read_text(encoding="utf-8")
        for needle in forbidden:
            assert needle not in source, f"Found forbidden {needle!r} in {path}"


def test_run_web_rag_mock_default() -> None:
    urls = ["https://example.com/bench", "https://example.com/risk"]
    result = _cul_web_rag.run_web_rag(query="cdp benchmark", urls=urls)

    assert result["tool"] == "cul_web_rag"
    assert result["honesty_label"] == "unit_verified"
    assert result["scout_mode"] == "mock"
    assert result["jev_mode"] == "fallback"
    assert result["raw_chars"] >= result["capsule_chars"]
    assert 0.0 <= result["reduction_pct"] <= 100.0
    assert result["blocked_urls"] == []

    md = result["markdown"]
    assert "->" in md
    assert "[UNTRUSTED_WEB_CONTENT]" in md
    assert "[/UNTRUSTED_WEB_CONTENT]" in md
    assert re.search(r"\[[^\]]+\]\(https://example\.com/[^)]+\)", md)
    assert any(f"`{item['category']}`" in md for item in result["evidence"])


def test_cli_markdown_and_json(capsys) -> None:
    md_rc = _cul_web_rag.main(
        [
            "--query",
            "cdp benchmark",
            "--urls",
            "https://example.com/bench",
            "https://example.com/risk",
        ]
    )
    assert md_rc == 0
    md_out = capsys.readouterr().out
    assert "# Evidence Capsule: cdp benchmark" in md_out
    assert "->" in md_out
    assert "[UNTRUSTED_WEB_CONTENT]" in md_out
    assert "[/UNTRUSTED_WEB_CONTENT]" in md_out

    json_rc = _cul_web_rag.main(
        [
            "--query",
            "cdp benchmark",
            "--urls",
            "https://example.com/bench",
            "https://example.com/risk",
            "--json",
        ]
    )
    assert json_rc == 0
    json_out = capsys.readouterr().out
    payload = json.loads(json_out)
    assert payload["tool"] == "cul_web_rag"
    assert payload["honesty_label"] == "unit_verified"
    assert payload["scout_mode"] == "mock"
    assert payload["jev_mode"] == "fallback"


def test_render_markdown_empty_evidence() -> None:
    md = _cul_web_rag.render_markdown_capsule(
        {
            "query": "empty check",
            "honesty_label": "unit_verified",
            "scout_mode": "mock",
            "jev_mode": "fallback",
            "raw_chars": 0,
            "capsule_chars": 0,
            "reduction_pct": 0.0,
            "kept_count": 0,
            "total_capsules": 0,
            "evidence": [],
        }
    )
    assert "No evidence matched" in md
    assert "[UNTRUSTED_WEB_CONTENT]" not in md


def test_ssrf_blocked_exit_code_2(capsys) -> None:
    rc = _cul_web_rag.main(
        [
            "--query",
            "ssrf",
            "--urls",
            "http://169.254.169.254/latest/meta-data/",
            "--scout-mode",
            "auto",
            "--format",
            "json",
        ]
    )
    assert rc == 2
    out = capsys.readouterr().out
    assert "BLOCKED_SSRF" in out
    payload = json.loads(out)
    assert len(payload["blocked_urls"]) == 1
    assert payload["blocked_urls"][0]["reason"] == "BLOCKED_SSRF"
    assert payload["urls_succeeded"] == 0


def test_ssrf_blocked_in_mock_mode() -> None:
    urls = [
        "file:///etc/passwd",
        "http://127.0.0.1:8080/secret",
        "http://localhost/admin",
        "http://169.254.169.254/latest/meta-data/",
        "https://example.com/ok",
    ]
    result = _cul_web_rag.run_web_rag(query="ok", urls=urls, scout_mode="mock")
    blocked_reasons = {b["url"]: b["reason"] for b in result["blocked_urls"]}
    assert blocked_reasons["file:///etc/passwd"] == "BLOCKED_SSRF"
    assert blocked_reasons["http://127.0.0.1:8080/secret"] == "BLOCKED_SSRF"
    assert blocked_reasons["http://localhost/admin"] == "BLOCKED_SSRF"
    assert blocked_reasons["http://169.254.169.254/latest/meta-data/"] == "BLOCKED_SSRF"
    assert "https://example.com/ok" not in blocked_reasons
    assert result["urls_requested"] == 5
    assert result["urls_succeeded"] == 1


def test_honesty_label_matrix(monkeypatch) -> None:
    url = "https://example.com/bench"
    fake_fetcher = SimpleNamespace(
        fetch_static_url=lambda u, **_kw: _static_ok_payload(u)
    )
    monkeypatch.setattr(_cul_web_rag, "_get_http_fetcher", lambda: fake_fetcher)

    r_mock_fb = _cul_web_rag.run_web_rag(
        query="bench", urls=[url], scout_mode="mock", jev_live=False
    )
    assert r_mock_fb["honesty_label"] == "unit_verified"

    r_mock_live_jev = _cul_web_rag.run_web_rag(
        query="bench", urls=[url], scout_mode="mock", jev_live=True, jev_fn=_fake_jev_live
    )
    assert r_mock_live_jev["honesty_label"] == "unit_verified"

    r_live_scout_fb_jev = _cul_web_rag.run_web_rag(
        query="bench",
        urls=[url],
        scout_mode="auto",
        jev_live=False,
        resolver=lambda _h: ["93.184.216.34"],
        robots_fetcher=_allow_all_robots,
    )
    assert r_live_scout_fb_jev["scout_mode"] == "live"
    assert r_live_scout_fb_jev["jev_mode"] == "fallback"
    assert r_live_scout_fb_jev["honesty_label"] == "live_verified_scout_fallback_jev"

    r_live_both = _cul_web_rag.run_web_rag(
        query="bench",
        urls=[url],
        scout_mode="auto",
        jev_live=True,
        jev_fn=_fake_jev_live,
        router_fn=_fake_router_live,
        resolver=lambda _h: ["93.184.216.34"],
        robots_fetcher=_allow_all_robots,
    )
    assert r_live_both["scout_mode"] == "live"
    assert r_live_both["jev_mode"] == "live"
    assert r_live_both["honesty_label"] == "live_verified"


def test_max_total_chars_budget_enforcement(monkeypatch) -> None:
    urls = ["https://example.com/a", "https://example.com/b", "https://example.com/c"]
    fake_fetcher = SimpleNamespace(
        fetch_static_url=lambda u, **_kw: _static_ok_payload(
            u, text=f"benchmark latency metric for {u} " + ("x" * 160)
        )
    )
    monkeypatch.setattr(_cul_web_rag, "_get_http_fetcher", lambda: fake_fetcher)

    result = _cul_web_rag.run_web_rag(
        query="benchmark latency",
        urls=urls,
        scout_mode="auto",
        max_total_chars=80,
        resolver=lambda _h: ["93.184.216.34"],
        robots_fetcher=_allow_all_robots,
    )
    total_snippet_chars = sum(len(e["snippet"]) for e in result["evidence"])
    assert total_snippet_chars <= 80
    assert result["capsule_chars"] == total_snippet_chars
    assert result["kept_count"] == len(result["evidence"])
    assert result["filtered_count"] == result["total_capsules"] - result["kept_count"]
    assert 0.0 <= result["reduction_pct"] <= 100.0


def test_untrusted_fences_and_verifiable_metadata() -> None:
    result = _cul_web_rag.run_web_rag(
        query="example bench",
        urls=["https://example.com/bench"],
        scout_mode="mock",
    )
    assert len(result["evidence"]) >= 1
    item = result["evidence"][0]
    assert item["untrusted_content"] is True
    assert item["final_url"] == "https://example.com/bench"
    assert isinstance(item["content_sha256"], str) and len(item["content_sha256"]) == 64
    assert "http_status" in item
    assert isinstance(item["byte_count"], int)
    assert "block_reason" in item

    md = result["markdown"]
    assert md.index("[UNTRUSTED_WEB_CONTENT]") < md.index("[/UNTRUSTED_WEB_CONTENT]")


def test_router_spa_shell_one_shot_escalation(monkeypatch) -> None:
    url = "https://example.com/docs/guide.html"
    calls: list[list[str]] = []

    fake_fetcher = SimpleNamespace(
        fetch_static_url=lambda u, **_kw: _static_ok_payload(
            u, text="<div id='root'></div>", is_spa_shell=True
        )
    )
    monkeypatch.setattr(_cul_web_rag, "_get_http_fetcher", lambda: fake_fetcher)

    def fake_scout_urls(target_urls, **_kw):
        calls.append(list(target_urls))
        return {
            "tool": "cul_research_scout",
            "mode": "live",
            "urls_requested": len(target_urls),
            "urls_succeeded": len(target_urls),
            "urls_failed": 0,
            "capsules": [
                {
                    "url": target_urls[0],
                    "final_url": target_urls[0],
                    "title": "Rendered SPA",
                    "headings": ["SPA Benchmark"],
                    "text_blocks": ["Rendered latency benchmark after hydration."],
                    "code_blocks": [],
                    "links": [],
                    "console_errors": [],
                    "elapsed_ms": 5.0,
                    "error": None,
                    "block_reason": None,
                }
            ],
        }

    monkeypatch.setattr(_cul_web_rag._scout, "scout_urls", fake_scout_urls)

    result = _cul_web_rag.run_web_rag(
        query="latency benchmark",
        urls=[url],
        scout_mode="auto",
        resolver=lambda _h: ["93.184.216.34"],
        robots_fetcher=_allow_all_robots,
    )
    assert calls == [[url]]
    assert result["escalated_urls"] == [url]
    assert result["scout_mode"] == "live"
    assert any("Rendered latency benchmark" in e["snippet"] for e in result["evidence"])


def test_no_escalation_on_blocked_url(monkeypatch) -> None:
    fetched: list[str] = []
    routed: list[str] = []
    scouted: list[list[str]] = []

    fake_fetcher = SimpleNamespace(
        fetch_static_url=lambda u, **_kw: (fetched.append(u), _static_ok_payload(u))[1]
    )
    fake_router = SimpleNamespace(
        route_url=lambda u, **_kw: (routed.append(u), {"url": u, "route": "static_http", "reason": "ok", "jev_receipt": None})[1],
        should_escalate_to_cdp=lambda _r: False,
    )
    monkeypatch.setattr(_cul_web_rag, "_get_http_fetcher", lambda: fake_fetcher)
    monkeypatch.setattr(_cul_web_rag, "_get_router", lambda: fake_router)
    monkeypatch.setattr(
        _cul_web_rag._scout,
        "scout_urls",
        lambda u, **_kw: (scouted.append(list(u)), {"capsules": [], "mode": "live"})[1],
    )

    result = _cul_web_rag.run_web_rag(
        query="ssrf",
        urls=["http://169.254.169.254/latest/meta-data/"],
        scout_mode="auto",
    )
    assert result["blocked_urls"][0]["reason"] == "BLOCKED_SSRF"
    assert fetched == []
    assert routed == []
    assert scouted == []


def test_cache_dir_and_no_cache_flags(tmp_path: Path) -> None:
    cache_dir = tmp_path / "web_rag_cache"
    urls = ["https://example.com/bench"]

    first = _cul_web_rag.run_web_rag(
        query="example bench",
        urls=urls,
        scout_mode="mock",
        cache_dir=cache_dir,
        cache_ttl_s=3600.0,
    )
    assert first["cache_hit"] is False

    second = _cul_web_rag.run_web_rag(
        query="example bench",
        urls=urls,
        scout_mode="mock",
        cache_dir=cache_dir,
        cache_ttl_s=3600.0,
    )
    assert second["cache_hit"] is True

    third = _cul_web_rag.run_web_rag(
        query="example bench",
        urls=urls,
        scout_mode="mock",
        cache_dir=cache_dir,
        cache_ttl_s=3600.0,
        no_cache=True,
    )
    assert third["cache_hit"] is False
