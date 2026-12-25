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

from fractalpus.cul.web_swarm import STATUS_ERROR, STATUS_HUMAN_HANDOFF_REQUIRED, STATUS_OK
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
    allow_public_https: bool = False,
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

    assert receipt["browser_mode"] == "persistent_profile"
    assert receipt["allow_live_browser_attach"] is False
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
        allow_public_https=False,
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
    from fractalpus.cul.web_swarm import WebSwarmOrchestrator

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
        allow_public_https=False,
        no_jev=True,
    )

    assert receipt["mode_used"] == "http"
    assert receipt["tabs_succeeded"] == len(urls)
