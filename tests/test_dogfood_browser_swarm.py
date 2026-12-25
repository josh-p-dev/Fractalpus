"""Behavioral tests for Ghost Hands isolated browser dogfood swarm."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CLI_SCRIPT = _REPO_ROOT / "scripts" / "cul_dogfood_browser.py"


class _FakeClock:
    """Deterministic monotonic clock paired with a non-blocking sleep stub."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        delay = max(0.0, float(seconds))
        self.sleeps.append(delay)
        self.now += delay


def _http_get(url: str) -> tuple[int, dict[str, str], bytes]:
    with urllib.request.urlopen(url, timeout=15) as resp:
        headers = {k.lower(): v for k, v in resp.headers.items()}
        return int(resp.status), headers, resp.read()


def _http_get_head_bytes(url: str, max_bytes: int = 1024) -> tuple[int, int, bytes]:
    with urllib.request.urlopen(url, timeout=15) as resp:
        content_length = int(resp.headers.get("Content-Length", "0"))
        sample = resp.read(max_bytes)
        return int(resp.status), content_length, sample


# ---------------------------------------------------------------------------
# 1. DomainRateLimiter behavioral invariants
# ---------------------------------------------------------------------------


def test_domain_rate_limiter_enforces_arxiv_and_github_spacing() -> None:
    from fractalpus.cul.dogfood_rate_limiter import DomainRateLimiter

    clock = _FakeClock()
    limiter = DomainRateLimiter(clock=clock, sleep_fn=clock.sleep)

    async def _run() -> dict[str, dict[str, int | float | None]]:
        await limiter.acquire("https://arxiv.org/abs/2501.00001")
        limiter.release("https://arxiv.org/abs/2501.00001")
        await limiter.acquire("https://www.arxiv.org/abs/2501.00002")
        limiter.release("https://www.arxiv.org/abs/2501.00002")

        await limiter.acquire("https://github.com/org/repo")
        limiter.release("https://github.com/org/repo")
        await limiter.acquire("https://github.com/org/repo/issues")
        limiter.release("https://github.com/org/repo/issues")
        return limiter.stats()

    stats = asyncio.run(_run())
    arxiv_spacing = stats["arxiv.org"]["min_observed_spacing_s"]
    github_spacing = stats["github.com"]["min_observed_spacing_s"]

    assert arxiv_spacing is not None and arxiv_spacing >= 3.0
    assert github_spacing is not None and github_spacing >= 1.0


def test_domain_rate_limiter_handles_429_retry_after_backoff_with_jitter() -> None:
    from fractalpus.cul.dogfood_rate_limiter import DomainRateLimiter

    clock = _FakeClock()
    limiter = DomainRateLimiter(clock=clock, sleep_fn=clock.sleep)

    backoff_first = limiter.record_http_status("https://github.com/org/repo", 429)
    assert backoff_first >= 1.0

    backoff_retry_after = limiter.record_http_status(
        "https://github.com/org/repo",
        429,
        retry_after="5",
    )
    assert backoff_retry_after >= 5.0

    async def _run() -> float:
        return await limiter.acquire("https://github.com/org/repo")

    wait_ms = asyncio.run(_run())
    assert wait_ms >= 5000.0
    assert limiter.stats()["github.com"]["status_429"] == 2


# ---------------------------------------------------------------------------
# 2. DogfoodLoopbackServer route invariants
# ---------------------------------------------------------------------------


def test_loopback_server_serves_all_dogfood_routes() -> None:
    from fractalpus.cul.dogfood_loopback_server import DogfoodLoopbackServer

    with DogfoodLoopbackServer() as server:
        for route in ("/canvas", "/forms", "/dynamic-dom"):
            status, _headers, body = _http_get(f"{server.base_url}{route}")
            assert status == 200
            assert len(body) > 0

        bloat_status, bloat_length, bloat_sample = _http_get_head_bytes(
            f"{server.base_url}/bloated-dom"
        )
        assert bloat_status == 200
        assert bloat_length > 16 * 1024 * 1024
        assert b"bloated-node" in bloat_sample

        gate_status, _headers, gate_body = _http_get(
            f"{server.base_url}/synthetic-captcha-gate"
        )
        gate_text = gate_body.decode("utf-8", errors="replace")
        assert gate_status == 200
        assert "cf-turnstile" in gate_text
        assert "Verify you are human" in gate_text


# ---------------------------------------------------------------------------
# 3. Chrome isolation, mode rejection & anti-throttling flags
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_mode", ["auto", "attach_user"])
def test_browser_swarm_rejects_disallowed_modes(bad_mode: str, tmp_path: Path) -> None:
    from fractalpus.cul.dogfood_browser_swarm import (
        PolicyBlockError,
        run_browser_dogfood_gauntlet,
    )

    with pytest.raises((ValueError, PolicyBlockError)):
        run_browser_dogfood_gauntlet(mode=bad_mode, artifact_root=tmp_path)


@pytest.mark.parametrize("bad_mode", ["auto", "attach_user"])
def test_cli_rejects_disallowed_modes_with_exit_code_2(bad_mode: str) -> None:
    proc = subprocess.run(
        [sys.executable, str(_CLI_SCRIPT), "--mode", bad_mode, "--json"],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2


def test_build_dogfood_chrome_args_includes_isolation_and_anti_throttling(
    tmp_path: Path,
) -> None:
    from fractalpus.cul.dogfood_browser_swarm import build_dogfood_chrome_args

    args = build_dogfood_chrome_args(profile_dir=tmp_path / "profile")
    joined = " ".join(args)

    assert "--window-position=-32000,-32000" in args
    assert "--disk-cache-size=268435456" in args
    for required_flag in (
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
    ):
        assert required_flag in joined


# ---------------------------------------------------------------------------
# 4. CDP denylist invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "denied_method",
    [
        "Network.getCookies",
        "Network.getAllCookies",
        "Storage.getCookies",
        "IndexedDB.requestData",
        "Browser.getHistories",
    ],
)
def test_cdp_denylist_blocks_sensitive_methods(denied_method: str) -> None:
    from fractalpus.cul.dogfood_browser_swarm import is_cdp_method_denied

    assert is_cdp_method_denied(denied_method) is True


@pytest.mark.parametrize(
    "allowed_method",
    [
        "Accessibility.getFullAXTree",
        "Page.captureScreenshot",
    ],
)
def test_cdp_denylist_allows_benign_read_methods(allowed_method: str) -> None:
    from fractalpus.cul.dogfood_browser_swarm import is_cdp_method_denied

    assert is_cdp_method_denied(allowed_method) is False


# ---------------------------------------------------------------------------
# 5. 16-tab gauntlet & Tab 16 HUMAN_HANDOFF_REQUIRED isolation
# ---------------------------------------------------------------------------


def test_16_tab_gauntlet_isolates_tab_16_and_reports_honest_metrics(
    tmp_path: Path,
) -> None:
    from fractalpus.cul.dogfood_browser_swarm import run_browser_dogfood_gauntlet

    report = run_browser_dogfood_gauntlet(
        mode="persistent_profile",
        max_tabs=16,
        artifact_root=tmp_path,
    )
    assert report["tabs_succeeded"] == 15
    assert report["tabs_handoff_required"] == 1
    assert report["tabs_failed"] == 0

    tabs = report.get("tabs", [])
    handoff_tabs = [t for t in tabs if t.get("status") == "HUMAN_HANDOFF_REQUIRED"]
    assert len(handoff_tabs) == 1
    tab16 = handoff_tabs[0]
    assert tab16["scope_isolated"] is True
    assert tab16["bypass_input_calls"] == 0
    assert tab16["preserved_open"] is True

    timing = report.get("timing", report)
    for key in (
        "queue_wait_ms",
        "exec_ms",
        "serial_ms",
        "parallel_ms",
        "measured_speedup_x",
    ):
        assert key in timing

    jev_meta = report.get("jev", report.get("hosted_jev", {}))
    assert jev_meta.get("local_only") is False
    assert jev_meta.get("zero_cost") is False


# ---------------------------------------------------------------------------
# 6. Ring-buffer cap & 24h TTL enforcement
# ---------------------------------------------------------------------------


def test_ring_buffer_enforces_ttl_video_ban_and_max_bytes(tmp_path: Path) -> None:
    from fractalpus.cul.dogfood_browser_swarm import enforce_ring_buffer_and_ttl

    old_file = tmp_path / "old.jpg"
    old_file.write_bytes(b"o" * 64)
    old_mtime = time.time() - (25 * 3600)
    os.utime(old_file, (old_mtime, old_mtime))

    video_mp4 = tmp_path / "capture.mp4"
    video_mp4.write_bytes(b"m" * 64)
    video_webm = tmp_path / "capture.webm"
    video_webm.write_bytes(b"w" * 64)

    fresh_a = tmp_path / "fresh_a.jpg"
    fresh_a.write_bytes(b"a" * 100)
    fresh_b = tmp_path / "fresh_b.jpg"
    fresh_b.write_bytes(b"b" * 100)

    enforce_ring_buffer_and_ttl(tmp_path, max_bytes=120, ttl_hours=24)

    assert not old_file.exists()
    assert not video_mp4.exists()
    assert not video_webm.exists()
    remaining_bytes = sum(p.stat().st_size for p in tmp_path.iterdir() if p.is_file())
    assert remaining_bytes <= 120


# ---------------------------------------------------------------------------
# 7. Redacted defects.jsonl privacy checks
# ---------------------------------------------------------------------------


def test_redacted_defects_jsonl_strips_forbidden_keys_and_user_paths(
    tmp_path: Path,
) -> None:
    from fractalpus.cul.dogfood_browser_swarm import write_redacted_defects_jsonl

    fake_user = "example_operator"
    raw_defect = {
        "id": "def-1",
        "kind": "dom_drift",
        "summary": f"Failed reading C:\\Users\\{fake_user}\\secret\\token.txt",
        "url": f"file:///home/{fake_user}/private.html",
        "cookies": "session=abc",
        "raw_dom": "<html>secret</html>",
        "headers": {"Authorization": "Bearer secret"},
        "authorization": "Bearer secret",
        "api_key": "sk-secret",
        "screenshot": "base64data",
        "video": "videodata",
        "cdp_ws_url": "ws://127.0.0.1:9222/devtools/browser/1",
        "profile_dir": f"C:\\Users\\{fake_user}\\chrome-profile",
    }

    defects_path = tmp_path / "defects.jsonl"
    write_redacted_defects_jsonl(defects_path, [raw_defect])

    text = defects_path.read_text(encoding="utf-8")
    assert fake_user not in text
    assert "sk-secret" not in text
    assert "Bearer secret" not in text

    record = json.loads(text.strip().splitlines()[0])
    for forbidden in (
        "cookies",
        "raw_dom",
        "headers",
        "authorization",
        "api_key",
        "screenshot",
        "video",
        "cdp_ws_url",
        "profile_dir",
    ):
        assert forbidden not in record


# ---------------------------------------------------------------------------
# 8. Public surface audit
# ---------------------------------------------------------------------------


def test_public_surface_audit_detects_stale_versions_and_writes_artifacts(
    tmp_path: Path,
) -> None:
    from fractalpus.cul.dogfood_browser_swarm import run_public_surface_audit

    def _fake_fetcher(url: str) -> tuple[int, str]:
        return 200, "<html><body>Fractalpus v1.0.0 legacy release notes</body></html>"

    artifact_root = tmp_path / "audit_out"
    result = run_public_surface_audit(
        artifact_root=artifact_root,
        http_fetcher=_fake_fetcher,
    )

    assert result is not None
    audit_json = artifact_root / "public_surface_audit.json"
    audit_md = artifact_root / "public_surface_audit.md"
    defects_jsonl = artifact_root / "defects.jsonl"

    assert audit_json.exists()
    assert audit_md.exists()
    assert defects_jsonl.exists()

    payload = json.loads(audit_json.read_text(encoding="utf-8"))
    assert "stale" in json.dumps(payload).lower() or "1.0.0" in json.dumps(payload)
