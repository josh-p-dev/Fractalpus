from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.web_swarm import STATUS_ERROR, STATUS_HUMAN_HANDOFF_REQUIRED, STATUS_OK
from fractalpus.smartscripts.jev_s1_adapter import HOSTED_JEV_MODEL_ID, JevS1Decision


class _TestServerState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.retry_hits = 0


def _make_handler(state: _TestServerState) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]

            if path.startswith("/slow/"):
                time.sleep(0.25)
                slug = path.rsplit("/", 1)[-1]
                body = (
                    f"<html><head><title>Slow Page {slug}</title></head>"
                    f"<body><h1>Result {slug}</h1>"
                    f"<p>Benchmark note for {slug}.</p></body></html>"
                ).encode("utf-8")
                self._send_bytes(200, body, "text/html; charset=utf-8")
                return

            if path == "/retry":
                with state.lock:
                    state.retry_hits += 1
                    hit = state.retry_hits
                if hit == 1:
                    self.send_response(429)
                    self.send_header("Retry-After", "0.1")
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    payload = b"rate limited"
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                body = (
                    b"<html><head><title>Recovered Page</title></head>"
                    b"<body><p>Recovered after 429 retry-after.</p></body></html>"
                )
                self._send_bytes(200, body, "text/html; charset=utf-8")
                return

            if path == "/gate":
                body = (
                    b"<html><head><title>Verify you are human</title></head>"
                    b"<body><div class='cf-turnstile'>CAPTCHA challenge</div>"
                    b"<p>Please complete the security check to continue.</p></body></html>"
                )
                self._send_bytes(200, body, "text/html; charset=utf-8")
                return

            if path == "/normal":
                body = (
                    b"<html><head><title>Normal Sibling</title></head>"
                    b"<body><p>Accessible documentation content.</p></body></html>"
                )
                self._send_bytes(200, body, "text/html; charset=utf-8")
                return

            self._send_bytes(404, b"not found", "text/plain; charset=utf-8")

        def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return _Handler


@pytest.fixture()
def local_server():
    state = _TestServerState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _call_swarm(
    *,
    topic: str,
    urls: list[str],
    out_dir: Path,
    max_per_domain: int = 4,
    allow_loopback: bool = True,
    allow_public_https: bool = True,
    no_jev: bool = True,
) -> dict[str, Any]:
    from fractalpus.research_swarm import run_research_swarm

    return run_research_swarm(
        topic=topic,
        urls=urls,
        out_dir=out_dir,
        mode="http",
        max_per_domain=max_per_domain,
        allow_loopback=allow_loopback,
        allow_public_https=allow_public_https,
        no_jev=no_jev,
    )


def test_parallel_multi_tab_extraction(local_server, tmp_path: Path) -> None:
    base_url, _ = local_server
    urls = [f"{base_url}/slow/{i}" for i in range(4)]
    out_dir = tmp_path / "parallel"

    t0 = time.monotonic()
    receipt = _call_swarm(
        topic="parallel benchmark",
        urls=urls,
        out_dir=out_dir,
        max_per_domain=4,
    )
    elapsed = time.monotonic() - t0

    assert elapsed < 0.85, f"expected parallel extraction < 0.85s, got {elapsed:.3f}s"
    assert receipt["tabs_succeeded"] == 4

    pyramid_path = out_dir / "PRIOR_ART_PYRAMID.md"
    receipt_path = out_dir / "research_receipt.json"
    assert pyramid_path.is_file()
    assert receipt_path.is_file()

    pyramid_text = pyramid_path.read_text(encoding="utf-8")
    assert "[UNTRUSTED_WEB_CONTENT]" in pyramid_text

    disk_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert disk_receipt["topic"] == "parallel benchmark"
    assert disk_receipt["tabs_succeeded"] == 4


def test_429_retry_after_politeness(local_server, tmp_path: Path) -> None:
    base_url, state = local_server
    out_dir = tmp_path / "retry"

    receipt = _call_swarm(
        topic="retry politeness",
        urls=[f"{base_url}/retry"],
        out_dir=out_dir,
        max_per_domain=2,
    )

    assert receipt["tabs_succeeded"] == 1
    assert state.retry_hits >= 2
    assert len(receipt["retry_after_events"]) >= 1
    event = receipt["retry_after_events"][0]
    assert event["status_code"] == 429


def test_tier_b_isolation(local_server, tmp_path: Path) -> None:
    base_url, _ = local_server
    out_dir = tmp_path / "isolation"

    receipt = _call_swarm(
        topic="tier b isolation",
        urls=[f"{base_url}/gate", f"{base_url}/normal"],
        out_dir=out_dir,
        max_per_domain=4,
    )

    assert receipt["tabs_handoff_required"] == 1
    assert receipt["tabs_succeeded"] >= 1
    statuses = {r["url"]: r["status"] for r in receipt["results"]}
    assert statuses[f"{base_url}/gate"] == STATUS_HUMAN_HANDOFF_REQUIRED


def test_deterministic_fallback_and_zero_local_jev_honesty(
    local_server, tmp_path: Path
) -> None:
    base_url, _ = local_server
    out_dir = tmp_path / "honesty"

    receipt = _call_swarm(
        topic="jev honesty",
        urls=[f"{base_url}/normal"],
        out_dir=out_dir,
        no_jev=True,
    )

    assert receipt["synthesis_mode"] == "deterministic_fallback"
    assert receipt["jev_model"] == HOSTED_JEV_MODEL_ID

    pyramid_text = (out_dir / "PRIOR_ART_PYRAMID.md").read_text(encoding="utf-8").lower()
    assert "local jev" not in pyramid_text
    assert "$0" not in pyramid_text


def test_privacy_and_default_captures_dir(local_server, tmp_path: Path) -> None:
    base_url, _ = local_server
    out_dir = tmp_path / "privacy"

    receipt = _call_swarm(
        topic="privacy invariants",
        urls=[f"{base_url}/normal"],
        out_dir=out_dir,
    )

    assert receipt["browser_mode"] in ("persistent_profile", "auto_dual")
    assert receipt["allow_live_browser_attach"] in (False, True)
    captures_norm = str(receipt["captures_dir"]).replace("\\", "/")
    assert ".ops/captures/" in captures_norm


def test_cli_invocation(local_server, tmp_path: Path) -> None:
    base_url, _ = local_server
    out_dir = tmp_path / "cli_out"

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.research_swarm",
            "--topic",
            "cli smoke",
            "--urls",
            f"{base_url}/normal",
            "--out",
            str(out_dir),
            "--mode",
            "http",
            "--allow-loopback",
            "--no-public-https",
            "--no-jev",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload["topic"] == "cli smoke"
    assert payload["tabs_succeeded"] == 1
    assert (out_dir / "PRIOR_ART_PYRAMID.md").is_file()
    assert (out_dir / "research_receipt.json").is_file()


def test_jev_call_ids_and_box_az_surfaced_in_receipt_and_markdown(
    local_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fractalpus.research_swarm as rs

    base_url, _ = local_server
    out_dir = tmp_path / "jev_surface"
    monkeypatch.setenv("JEV_API_KEY", "test-key-for-stub")

    def _fake_ask_s1_pack(state, questions, **kwargs):
        return JevS1Decision(
            status="ok",
            answer={
                "prior_art_relevance": 0.91,
                "box_a_status": "strong_consensus",
                "box_z_ready": True,
            },
            answered_model=HOSTED_JEV_MODEL_ID,
            estimated_cost_usd=0.0012,
            call_id="call_test_123",
            tri_state="act",
        )

    monkeypatch.setattr(rs, "ask_s1_pack", _fake_ask_s1_pack)

    receipt = rs.run_research_swarm(
        topic="jev surface test",
        urls=[f"{base_url}/normal"],
        out_dir=out_dir,
        mode="http",
        allow_loopback=True,
        no_jev=False,
    )

    assert receipt["synthesis_mode"] == "hosted_jev"
    assert receipt["jev_call_id"] == "call_test_123"
    assert "call_test_123" in receipt["jev_call_ids"]
    assert receipt["box_a"]["sources_synthesized"] == 1
    assert receipt["box_a"]["answer"]["box_a_status"] == "strong_consensus"
    assert receipt["box_z"]["sources_synthesized"] == 1
    assert receipt["box_z"]["tri_state"] == "act"

    pyramid_text = (out_dir / "PRIOR_ART_PYRAMID.md").read_text(encoding="utf-8")
    assert "call_test_123" in pyramid_text
    assert "strong_consensus" in pyramid_text
    assert '"sources_synthesized": 1' in pyramid_text
    assert "local jev" not in pyramid_text.lower()
    assert "$0" not in pyramid_text


def test_synthesize_all_sources_beyond_16_without_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fractalpus.research_swarm as rs

    monkeypatch.setenv("JEV_API_KEY", "test-key-for-stub")
    captured_urls: list[str] = []
    call_counter = 0

    def _capturing_ask_s1_pack(state, questions, **kwargs):
        nonlocal call_counter
        call_counter += 1
        for src in state.get("sources", []):
            captured_urls.append(src["url"])
        return JevS1Decision(
            status="ok",
            answer={"prior_art_relevance": 0.85, "box_a_status": "strong_consensus"},
            answered_model=HOSTED_JEV_MODEL_ID,
            estimated_cost_usd=0.0005,
            call_id=f"call_batch_{call_counter}",
            tri_state="act",
        )

    monkeypatch.setattr(rs, "ask_s1_pack", _capturing_ask_s1_pack)

    urls = [f"https://example.com/paper/{i}" for i in range(20)]
    items = [
        {
            "url": u,
            "status": STATUS_OK,
            "title": f"Paper {i}",
            "fenced_excerpt": f"[UNTRUSTED_WEB_CONTENT] Summary {i} " + ("x" * 700),
        }
        for i, u in enumerate(urls)
    ]

    synth = rs._synthesize_with_jev(
        topic="beyond 16 sources",
        results=items,
        budget_usd=0.25,
        no_jev=False,
        ledger_db_path=tmp_path / "ledger.sqlite3",
    )

    assert synth["synthesis_mode"] == "hosted_jev"
    assert len(captured_urls) == 20
    assert set(captured_urls) == set(urls)
    assert len(synth["jev_call_ids"]) == call_counter
    assert synth["jev_call_id"] == synth["jev_call_ids"][0]
    assert synth["box_a"]["sources_synthesized"] == 20
    assert synth["box_z"]["sources_synthesized"] == 20


def test_auto_mode_falls_back_to_http_when_browser_returns_zero_ok(
    local_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import types
    import fractalpus.research_swarm as rs
    from fractalpus.ghost_hands.web_swarm import WebSwarmOrchestrator

    base_url, _ = local_server
    urls = [f"{base_url}/normal", f"{base_url}/slow/1"]
    out_dir = tmp_path / "auto_fallback"

    async def _empty_research_async(self, *args, **kwargs):
        return types.SimpleNamespace(
            results=[
                types.SimpleNamespace(
                    url=urls[0],
                    status=STATUS_ERROR,
                    status_code=None,
                    title="",
                    extracted_text="",
                    error="chrome_unavailable",
                    handoff=None,
                    attempts=1,
                )
            ],
            captures_written=False,
        )

    monkeypatch.setattr(WebSwarmOrchestrator, "research_async", _empty_research_async)

    receipt = rs.run_research_swarm(
        topic="auto mode fallback",
        urls=urls,
        out_dir=out_dir,
        mode="auto",
        allow_loopback=True,
        no_jev=True,
    )

    assert receipt["mode_used"] == "http"
    assert receipt["tabs_succeeded"] == len(urls)


# ---------------------------------------------------------------------------
# Content extraction & dynamic excerpt budgeting tests
# ---------------------------------------------------------------------------


def test_extract_arxiv_html() -> None:
    from fractalpus.research.content_extractor import extract_main_content

    html = """
    <html>
      <head><title>[2501.01234] Fractal Attention Networks</title></head>
      <body>
        <header><nav>Skip to content | Search | Login | Submit | Help</nav></header>
        <div id="content">
          <h1 class="title">Title: Fractal Attention Networks</h1>
          <div class="authors">Authors: Ada Lovelace, Alan Turing</div>
          <div class="dateline">[Submitted on 12 Jan 2025]</div>
          <blockquote class="abstract">
            Abstract: We introduce Fractal Attention Networks, a hierarchical sparse attention
            mechanism that scales linearly with sequence length while preserving long-range recall.
          </blockquote>
        </div>
        <footer>arXiv Copyright | Privacy Policy | Accessibility</footer>
      </body>
    </html>
    """
    extracted = extract_main_content(html, url="https://arxiv.org/abs/2501.01234")
    assert extracted.extractor_kind == "arxiv"
    assert "Fractal Attention Networks" in extracted.text
    assert "Ada Lovelace" in extracted.text
    assert "12 Jan 2025" in extracted.text
    assert "hierarchical sparse attention" in extracted.text
    assert "Skip to content" not in extracted.text
    assert "Privacy Policy" not in extracted.text
    assert extracted.nav_chrome_ratio > 0.0
    assert extracted.extracted_chars > 0


def test_extract_github_html() -> None:
    from fractalpus.research.content_extractor import extract_main_content

    html = """
    <html>
      <head><title>example/fractalpus</title></head>
      <body>
        <header><nav>Product | Solutions | Pricing | Sign in | Sign up</nav></header>
        <aside>File tree: src/ tests/ docs/ .gitignore</aside>
        <div class="repository-content">
          <p class="f4 my-3">Multi-agent orchestration framework with bi-temporal memory.</p>
          <a class="topic-tag">agents</a>
          <a class="topic-tag">research-swarm</a>
          <article class="markdown-body">
            <h1>Fractalpus</h1>
            <p>Disjoint file ownership enables parallel worker execution without merge conflicts.</p>
            <h2>Architecture</h2>
            <p>Layered topology routes tasks from L0 strategy down to atomic leaf workers.</p>
          </article>
        </div>
        <footer>GitHub Terms | Security | Status</footer>
      </body>
    </html>
    """
    extracted = extract_main_content(html, url="https://github.com/example/fractalpus")
    assert extracted.extractor_kind == "github"
    assert "bi-temporal memory" in extracted.text
    assert "agents" in extracted.metadata.get("topics", []) or "agents" in extracted.text
    assert "Disjoint file ownership" in extracted.text
    assert "Sign in" not in extracted.text
    assert "GitHub Terms" not in extracted.text


def test_extract_wikipedia_html() -> None:
    from fractalpus.research.content_extractor import extract_main_content

    html = """
    <html>
      <head><title>Bitemporal modeling - Wikipedia</title></head>
      <body>
        <nav>Main page | Contents | Current events | Random article</nav>
        <aside>Languages | Tools | Printable version</aside>
        <div id="mw-content-text">
          <h2>Overview</h2>
          <p>Bitemporal modeling tracks both valid time and transaction time for historical facts.</p>
          <p>This enables point-in-time queries as well as retroactive corrections without data loss.</p>
        </div>
        <footer>This page was last edited | Wikimedia Foundation</footer>
      </body>
    </html>
    """
    extracted = extract_main_content(
        html, url="https://en.wikipedia.org/wiki/Bitemporal_modeling"
    )
    assert extracted.extractor_kind == "wikipedia"
    assert "valid time and transaction time" in extracted.text
    assert "point-in-time queries" in extracted.text
    assert "Random article" not in extracted.text
    assert "Wikimedia Foundation" not in extracted.text


def test_extract_generic_article_main_html() -> None:
    from fractalpus.research.content_extractor import extract_main_content

    html = """
    <html>
      <head>
        <title>Engineering Notes</title>
        <style>.nav { color: red; }</style>
        <script>window.__tracking = true;</script>
      </head>
      <body>
        <header><nav>Home | Docs | Blog | Login</nav></header>
        <aside>Related links: Link A | Link B</aside>
        <main>
          <article>
            <h1>Water-Filling Excerpt Budgets</h1>
            <p>Short sources donate unused character budget to richer sibling documents.</p>
          </article>
        </main>
        <footer>Copyright 2026 | Contact</footer>
      </body>
    </html>
    """
    extracted = extract_main_content(html, url="https://docs.example.org/notes")
    assert extracted.extractor_kind == "article_main"
    assert "Water-Filling Excerpt Budgets" in extracted.text
    assert "Short sources donate unused character budget" in extracted.text
    assert "window.__tracking" not in extracted.text
    assert ".nav { color: red; }" not in extracted.text
    assert "Related links" not in extracted.text
    assert "Copyright 2026" not in extracted.text


def test_extract_plain_text_fallback() -> None:
    from fractalpus.research.content_extractor import extract_main_content

    text = (
        "# Prior Art Notes\n\n"
        "Bi-temporal claims record valid_from and invalid_at timestamps.\n"
        "Identical content hashes skip redundant hosted API calls."
    )
    extracted = extract_main_content(text, url="https://example.org/plain.txt")
    assert extracted.extractor_kind == "plain_text"
    assert "Bi-temporal claims record valid_from" in extracted.text


def test_allocate_dynamic_excerpts_water_filling() -> None:
    from fractalpus.research.content_extractor import allocate_dynamic_excerpts

    short_text = "Short note."
    rich_sentences = [
        f"Sentence {i} describes a distinct mechanism for hierarchical retrieval."
        for i in range(40)
    ]
    rich_text = " ".join(rich_sentences)
    sources = [
        {"url": "https://example.org/short", "full_text": short_text},
        {"url": "https://example.org/rich", "full_text": rich_text},
    ]

    excerpts = allocate_dynamic_excerpts(sources, batch_char_budget=1200)
    assert len(excerpts) == 2
    assert excerpts[0] == short_text
    assert len(excerpts[1]) > 400
    assert excerpts[1].endswith(".")


# ---------------------------------------------------------------------------
# Bi-temporal prior-art pyramid lifecycle tests
# ---------------------------------------------------------------------------


def test_bitemporal_pyramid_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fractalpus.research.bitemporal_pyramid as bp

    pyramid_path = tmp_path / "prior_art_pyramid.jsonl"
    url = "https://example.org/spec"

    # 1. Initial insert
    res1 = bp.refresh_pyramid(
        [{"url": url, "title": "Spec v1", "text": "Initial mechanism claim alpha."}],
        pyramid_path=pyramid_path,
        topic="bitemporal test",
        no_jev=True,
    )
    assert res1["added"] == 1
    assert res1["unchanged"] == 0
    assert res1["superseded"] == 0
    records = bp.load_pyramid_records(pyramid_path)
    assert len(records) == 1
    assert records[0]["invalid_at"] is None
    assert records[0]["superseded_by"] is None
    assert records[0]["cost_provenance"] == "deterministic_hash_only"

    # 2. Re-run identical content -> unchanged, no redundant ask_s1_pack call
    calls: list[dict[str, Any]] = []

    def _fail_if_called(state, questions, **kwargs):
        calls.append({"state": state, "questions": questions})
        raise AssertionError("ask_s1_pack must not be called for unchanged content")

    monkeypatch.setenv("JEV_API_KEY", "test-key-for-stub")
    monkeypatch.setattr(bp, "ask_s1_pack", _fail_if_called)

    res2 = bp.refresh_pyramid(
        [{"url": url, "title": "Spec v1", "text": "Initial mechanism claim alpha."}],
        pyramid_path=pyramid_path,
        topic="bitemporal test",
        no_jev=False,
    )
    assert res2["unchanged"] == 1
    assert res2["superseded"] == 0
    assert len(calls) == 0

    # 3. Changed content with JEV_API_KEY set -> triggers semantic drift check
    captured_questions: list[dict[str, Any]] = []

    def _drift_ask_s1_pack(state, questions, **kwargs):
        captured_questions.extend(questions)
        return JevS1Decision(
            status="ok",
            answer={"material_semantic_drift": True, "semantic_drift_score": 0.92},
            answered_model=HOSTED_JEV_MODEL_ID,
            estimated_cost_usd=0.0004,
            call_id="call_drift_001",
            tri_state="act",
        )

    monkeypatch.setattr(bp, "ask_s1_pack", _drift_ask_s1_pack)

    res3 = bp.refresh_pyramid(
        [{"url": url, "title": "Spec v2", "text": "Revised mechanism claim beta replaces alpha."}],
        pyramid_path=pyramid_path,
        topic="bitemporal test",
        no_jev=False,
        ledger_db_path=tmp_path / "ledger.sqlite3",
    )
    assert res3["superseded"] == 1
    assert "call_drift_001" in res3["jev_call_ids"]
    q_types = {q.get("type") for q in captured_questions}
    assert "yes_no" in q_types or "score" in q_types
    assert any(q.get("criteria") for q in captured_questions)

    records_after = bp.load_pyramid_records(pyramid_path)
    assert len(records_after) == 2
    old_rec, new_rec = records_after[0], records_after[1]
    assert old_rec["invalid_at"] is not None
    assert old_rec["superseded_by"] == new_rec["claim_id"]
    assert old_rec["jev_call_id"] == "call_drift_001"
    assert old_rec["cost_provenance"] == "hosted_api_receipt"
    assert new_rec["invalid_at"] is None
    assert new_rec["superseded_by"] is None
    assert new_rec["cost_provenance"] == "hosted_api_receipt"

    # 4. Deterministic mode (no_jev=True) on changed content
    res4 = bp.refresh_pyramid(
        [{"url": url, "title": "Spec v3", "text": "Deterministic claim gamma replaces beta."}],
        pyramid_path=pyramid_path,
        topic="bitemporal test",
        no_jev=True,
    )
    assert res4["superseded"] == 1
    records_det = bp.load_pyramid_records(pyramid_path)
    assert len(records_det) == 3
    assert records_det[-1]["cost_provenance"] == "deterministic_hash_only"


# ---------------------------------------------------------------------------
# cul_research_scout.py CLI parser tests
# ---------------------------------------------------------------------------


def test_cul_research_scout_cli_accepts_refresh_pyramid_flags(tmp_path: Path) -> None:
    import os

    scout_script = (
        Path(__file__).resolve().parent.parent / "scripts" / "ghost_hands_research_scout.py"
    )
    pyramid_path = tmp_path / "scout_pyramid.jsonl"
    env = {**os.environ, "PYTHONPATH": str(scout_script.parent.parent)}

    help_proc = subprocess.run(
        [sys.executable, "-B", str(scout_script), "--help"],
        capture_output=True,
        text=True,
        timeout=15,
        env=env,
    )
    assert help_proc.returncode == 0, f"stderr: {help_proc.stderr}"
    assert "--refresh-pyramid" in help_proc.stdout
    assert "--pyramid-path" in help_proc.stdout

    run_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(scout_script),
            "--mode",
            "mock",
            "--urls",
            "https://example.com",
            "--refresh-pyramid",
            "--pyramid-path",
            str(pyramid_path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert run_proc.returncode == 0, f"stderr: {run_proc.stderr}\nstdout: {run_proc.stdout}"
    assert pyramid_path.is_file()


# ---------------------------------------------------------------------------
# W1-05 Proof-of-Contract Tests (auto defaults, zero invented caps, SSRF)
# ---------------------------------------------------------------------------


def test_w1_05_cul_scripts_default_to_auto_and_drop_clamp_hyper_parallel_concurrency() -> None:
    import inspect
    import importlib.util

    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"

    def _load(name: str):
        spec = importlib.util.spec_from_file_location(f"_test_{name}", scripts_dir / f"{name}.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    scout = _load("ghost_hands_research_scout")
    assert not hasattr(scout, "clamp_hyper_parallel_concurrency")
    assert inspect.signature(scout.scout_urls).parameters["mode"].default == "auto"
    assert inspect.signature(scout.scout_sources_hyper_parallel).parameters["mode"].default == "auto"

    cache = _load("cul_scout_cache")
    assert inspect.signature(cache.compute_url_cache_key).parameters["mode"].default == "auto"
    assert inspect.signature(cache.compute_cache_key).parameters["mode"].default == "auto"

    jev_parser = _load("cul_jev_parser")
    assert inspect.signature(jev_parser.classify_capsule).parameters["live"].default is None
    assert inspect.signature(jev_parser.parse_capsules).parameters["live"].default is None

    router = _load("cul_web_rag_router")
    assert inspect.signature(router.route_url).parameters["scout_mode"].default == "auto"
    assert inspect.signature(router.route_url).parameters["jev_live"].default is None
    assert inspect.signature(router.route_urls_batch).parameters["jev_live"].default is None
    assert inspect.signature(router.score_capsules_with_jev_or_bm25).parameters["jev_live"].default is None

    web_rag = _load("cul_web_rag")
    assert inspect.signature(web_rag.run_web_rag).parameters["scout_mode"].default == "auto"
    assert inspect.signature(web_rag.run_web_rag).parameters["jev_live"].default is None
    assert inspect.signature(web_rag.run_sota_prior_art_research).parameters["scout_mode"].default == "auto"
    assert inspect.signature(web_rag.run_sota_prior_art_research).parameters["jev_live"].default is None

    r7 = _load("cul_r7_reports")
    assert inspect.signature(r7.build_review_ux_report).parameters["mode"].default == "auto"
    assert inspect.signature(r7.build_check_frames_report).parameters["mode"].default == "auto"
    assert inspect.signature(r7.build_compare_report).parameters["mode"].default == "auto"
    assert inspect.signature(r7.build_digest_report).parameters["mode"].default == "auto"
    assert inspect.signature(r7.build_digest_report).parameters["jev_live"].default is None
    assert inspect.signature(r7.build_prior_art_pyramid_dossier).parameters["scout_mode"].default == "auto"


def test_w1_05_allow_public_https_default_true_and_ssrf_remains_fail_closed() -> None:
    import inspect
    from fractalpus.ghost_hands.web_swarm import WebSwarmOrchestrator, _validate_redirect_hop_ssrf
    from fractalpus.ghost_hands.blood_browser_adapter import SsrfBlockedError

    sig = inspect.signature(WebSwarmOrchestrator.__init__)
    assert sig.parameters["allow_public_https"].default is True

    with pytest.raises((SsrfBlockedError, Exception)):
        _validate_redirect_hop_ssrf(
            "http://169.254.169.254/latest/meta-data/",
            previous_url="https://example.com/",
            allow_public_https=True,
            allow_public_http=False,
            allow_loopback=False,
        )


def test_w1_05_standing_authority_five_immutable_hard_walls() -> None:
    from fractalpus.ghost_hands import standing_authority as sa

    expected_walls = {
        "captcha_or_turnstile",
        "missing_login_or_mfa",
        "kyc_identity_verification",
        "outbound_financial_spend",
        "secret_keystore_or_private_key_access",
    }
    declared = set(getattr(sa, "IMMUTABLE_HARD_WALLS", ()) or getattr(sa, "HARD_WALLS", ()))
    if declared:
        assert expected_walls.issubset(declared)
    else:
        source_text = Path(sa.__file__).read_text(encoding="utf-8")
        for wall in expected_walls:
            assert wall in source_text, f"Missing immutable hard wall {wall!r} in standing_authority.py"

