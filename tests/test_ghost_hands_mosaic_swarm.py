"""Tests for Ghost Hands AIMD concurrency governor, swarm mosaic, and CLI."""

from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import get_command_spec, scan_command_metadata
from fractalpus.ghost_hands.aimd_governor import (
    AimdConcurrencyGovernor,
    AimdDecision,
    HostTelemetry,
    probe_host_telemetry,
)
from fractalpus.ghost_hands.swarm_mosaic import (
    GhostHandsSwarmOrchestrator,
    SurfaceKind,
    SurfaceStatus,
    WatchableMosaicServer,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
IMPL_FILES = (
    REPO_ROOT / "fractalpus" / "ghost_hands" / "aimd_governor.py",
    REPO_ROOT / "fractalpus" / "ghost_hands" / "swarm_mosaic.py",
    REPO_ROOT / "fractalpus" / "commands" / "hands_swarm_cmd.py",
)
ALL_FOUR_FILES = (*IMPL_FILES, Path(__file__).resolve())


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
) -> tuple[int, str, dict[str, str]]:
    req = urllib.request.Request(url, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8"), dict(resp.headers.items())
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8"), dict(exc.headers.items())


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ---------------------------------------------------------------------------
# 1. Hygiene gates
# ---------------------------------------------------------------------------


def test_hygiene_zero_forbidden_legacy_acronym() -> None:
    token = "c" + "ul"
    patterns = (
        re.compile(r"\b" + token + r"\b", re.IGNORECASE),
        re.compile(token + r"_", re.IGNORECASE),
        re.compile(r"_" + token, re.IGNORECASE),
    )
    for path in ALL_FOUR_FILES:
        assert path.exists(), f"Missing expected file: {path}"
        text = path.read_text(encoding="utf-8")
        for pattern in patterns:
            matches = pattern.findall(text)
            assert not matches, f"{path.name} matched forbidden pattern {pattern.pattern}: {matches}"


def test_hygiene_zero_invented_caps() -> None:
    cap_patterns = (
        re.compile(r"\bMAX_TABS\b"),
        re.compile(r"\bMAX_WORKERS\b"),
        re.compile(r"HARD_CAP_"),
        re.compile(r"clamp_.*_concurrency"),
    )
    for path in IMPL_FILES:
        text = path.read_text(encoding="utf-8")
        for pattern in cap_patterns:
            matches = pattern.findall(text)
            assert not matches, f"{path.name} matched forbidden cap pattern {pattern.pattern}: {matches}"


# ---------------------------------------------------------------------------
# 2. AimdConcurrencyGovernor
# ---------------------------------------------------------------------------


def test_aimd_scales_additively_beyond_100_without_cap() -> None:
    clock = _FakeClock()
    probe = lambda: HostTelemetry(
        free_ram_mb=8192.0,
        total_ram_mb=16384.0,
        cpu_percent=20.0,
        timestamp=clock(),
        source="fake",
    )
    gov = AimdConcurrencyGovernor(
        initial_concurrency=1,
        additive_step=1,
        telemetry_probe=probe,
        clock=clock,
    )
    for _ in range(120):
        decision = gov.evaluate()
        assert decision.action == "scale_up"
        assert decision.new_concurrency == decision.previous_concurrency + 1
        clock.advance(1.0)
    assert gov.current_concurrency == 121


def test_aimd_backoff_on_ram_stress() -> None:
    clock = _FakeClock()
    probe = lambda: HostTelemetry(
        free_ram_mb=256.0,
        total_ram_mb=16384.0,
        cpu_percent=10.0,
        timestamp=clock(),
        source="fake",
    )
    gov = AimdConcurrencyGovernor(
        initial_concurrency=10,
        backoff_factor=0.5,
        min_free_ram_mb=1024.0,
        telemetry_probe=probe,
        clock=clock,
    )
    decision = gov.evaluate()
    assert decision.action == "backoff"
    assert decision.previous_concurrency == 10
    assert decision.new_concurrency == 5
    assert "ram" in " ".join(decision.pressure_sources).lower()


def test_aimd_backoff_on_cpu_stress() -> None:
    clock = _FakeClock()
    probe = lambda: HostTelemetry(
        free_ram_mb=8192.0,
        total_ram_mb=16384.0,
        cpu_percent=97.0,
        timestamp=clock(),
        source="fake",
    )
    gov = AimdConcurrencyGovernor(
        initial_concurrency=8,
        backoff_factor=0.5,
        max_cpu_percent=85.0,
        telemetry_probe=probe,
        clock=clock,
    )
    decision = gov.evaluate()
    assert decision.action == "backoff"
    assert decision.previous_concurrency == 8
    assert decision.new_concurrency == 4
    assert "cpu" in " ".join(decision.pressure_sources).lower()


def test_aimd_http_429_backoff_cooldown_and_recovery() -> None:
    clock = _FakeClock()
    probe = lambda: HostTelemetry(
        free_ram_mb=8192.0,
        total_ram_mb=16384.0,
        cpu_percent=15.0,
        timestamp=clock(),
        source="fake",
    )
    gov = AimdConcurrencyGovernor(
        initial_concurrency=12,
        backoff_factor=0.5,
        telemetry_probe=probe,
        clock=clock,
    )

    hit = gov.record_http_429(retry_after_seconds=10.0)
    assert hit.action == "backoff"
    assert hit.previous_concurrency == 12
    assert hit.new_concurrency == 6
    assert gov.is_in_cooldown()

    clock.advance(4.0)
    held = gov.evaluate()
    assert held.action == "hold"
    assert held.pressure_sources == ("http_429_cooldown",)
    assert held.retry_after_seconds == pytest.approx(6.0, abs=0.01)

    clock.advance(7.0)
    assert not gov.is_in_cooldown()
    recovered = gov.evaluate()
    assert recovered.action == "scale_up"
    assert recovered.new_concurrency == 7


def test_aimd_decision_receipt_and_thread_safety() -> None:
    clock = _FakeClock()
    probe = lambda: HostTelemetry(
        free_ram_mb=8192.0,
        total_ram_mb=16384.0,
        cpu_percent=10.0,
        timestamp=clock(),
        source="fake",
    )
    gov = AimdConcurrencyGovernor(
        initial_concurrency=1,
        additive_step=1,
        telemetry_probe=probe,
        clock=clock,
    )
    decisions: list[AimdDecision] = []
    lock = threading.Lock()

    def worker() -> None:
        for _ in range(10):
            d = gov.evaluate()
            with lock:
                decisions.append(d)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
        assert not t.is_alive()

    assert len(decisions) == 50
    assert gov.current_concurrency == 51
    receipt = decisions[-1].to_dict()
    assert receipt["action"] == "scale_up"
    assert isinstance(receipt["telemetry"], dict)
    assert receipt["telemetry"]["source"] == "fake"


def test_probe_host_telemetry_smoke() -> None:
    tel = probe_host_telemetry()
    assert tel.total_ram_mb > 0
    assert bool(tel.source)


# ---------------------------------------------------------------------------
# 3. GhostHandsSwarmOrchestrator
# ---------------------------------------------------------------------------


def test_orchestrator_tier_b_sibling_isolation_low_initial_concurrency() -> None:
    clock = _FakeClock()
    probe = lambda: HostTelemetry(
        free_ram_mb=512.0,
        total_ram_mb=16384.0,
        cpu_percent=10.0,
        timestamp=clock(),
        source="fake",
    )
    gov = AimdConcurrencyGovernor(
        initial_concurrency=1,
        additive_step=1,
        min_free_ram_mb=1024.0,
        telemetry_probe=probe,
        clock=clock,
    )
    orch = GhostHandsSwarmOrchestrator(governor=gov)
    surfaces = [
        orch.register_surface("surface-a", SurfaceKind.HDESK, "Checkout"),
        orch.register_surface("surface-b", SurfaceKind.BROWSER_TAB_GROUP, "Search"),
        orch.register_surface("surface-c", SurfaceKind.HDESK, "Docs"),
        orch.register_surface("surface-d", SurfaceKind.BROWSER_TAB_GROUP, "Metrics"),
    ]

    a_paused = threading.Event()
    siblings_done = threading.Event()
    completed_siblings: set[str] = set()
    lock = threading.Lock()

    def worker(surface: Any) -> str:
        if surface.surface_id == "surface-a":
            a_paused.set()
            resumed = orch.trigger_tier_b_wall(
                "surface-a",
                "payment_confirmation",
                wait=True,
                timeout=5.0,
            )
            assert resumed is True
            return "a-done"
        with lock:
            completed_siblings.add(surface.surface_id)
            if len(completed_siblings) == 3:
                siblings_done.set()
        return f"{surface.surface_id}-done"

    run_result: dict[str, Any] = {}

    def run_all() -> None:
        run_result.update(orch.run_swarm(surfaces, worker_fn=worker))

    runner = threading.Thread(target=run_all, daemon=True)
    runner.start()

    assert a_paused.wait(timeout=3.0)
    assert siblings_done.wait(timeout=3.0), "Siblings stalled while surface-a was Tier-B paused"
    surface_a = orch.get_surface("surface-a")
    assert surface_a is not None
    assert surface_a.status == SurfaceStatus.PAUSED_TIER_B
    assert surface_a.tier_b_wall_reason == "payment_confirmation"

    orch.resume_surface("surface-a")
    runner.join(timeout=5.0)
    assert not runner.is_alive()

    for sid in ("surface-a", "surface-b", "surface-c", "surface-d"):
        assert run_result[sid].status == SurfaceStatus.COMPLETED


def test_orchestrator_surface_controls_and_snapshot() -> None:
    orch = GhostHandsSwarmOrchestrator()
    orch.register_surface("s1", SurfaceKind.HDESK, "Desktop 1")
    orch.update_surface_preview("s1", "hello preview", log_line="booted")

    s = orch.pause_surface("s1", reason="user_check")
    assert s.status == SurfaceStatus.PAUSED_USER

    s = orch.take_control("s1")
    assert s.status == SurfaceStatus.HUMAN_CONTROL

    s = orch.resume_surface("s1")
    assert s.status == SurfaceStatus.RUNNING
    assert s.tier_b_wall_reason is None
    assert s.preview_text == "hello preview"
    assert "booted" in s.logs

    snap = orch.snapshot()
    assert snap["surface_count"] == 1
    assert "governor" in snap
    assert isinstance(snap["surfaces"], list)


# ---------------------------------------------------------------------------
# 4. WatchableMosaicServer
# ---------------------------------------------------------------------------


def test_mosaic_server_rejects_non_loopback() -> None:
    orch = GhostHandsSwarmOrchestrator()
    with pytest.raises(ValueError):
        WatchableMosaicServer(orch, host="0.0.0.0")


def test_mosaic_server_auth_html_api_and_cleanup() -> None:
    orch = GhostHandsSwarmOrchestrator()
    orch.register_surface("tile-1", SurfaceKind.BROWSER_TAB_GROUP, "Tab Group 1")

    with WatchableMosaicServer(orch, host="127.0.0.1", port=0) as server:
        assert server.host == "127.0.0.1"
        assert server.port > 0
        base = f"http://127.0.0.1:{server.port}"

        # Unauthorized: missing and wrong token
        code, body, _ = _http_request(f"{base}/api/state")
        assert code == 401
        assert json.loads(body)["error"] == "unauthorized"

        code, body, _ = _http_request(f"{base}/api/state?token=wrong-token")
        assert code == 401
        assert json.loads(body)["error"] == "unauthorized"

        # Authorized via Bearer header
        code, body, _ = _http_request(
            f"{base}/api/state",
            headers={"Authorization": f"Bearer {server.token}"},
        )
        assert code == 200
        state = json.loads(body)
        assert "governor" in state
        assert state["surface_count"] == 1

        # Authorized via query token + HTML5 dark mode + zero external CDNs
        code, html, _ = _http_request(server.url)
        assert code == 200
        assert "<!DOCTYPE html>" in html or "<!doctype html>" in html.lower()
        assert not re.search(r'<(script|link)\b[^>]*https?://', html, re.IGNORECASE)

        # POST control endpoints
        headers = {"Authorization": f"Bearer {server.token}"}
        code, body, _ = _http_request(f"{base}/api/surfaces/tile-1/pause", method="POST", headers=headers)
        assert code == 200
        assert json.loads(body)["status"] == SurfaceStatus.PAUSED_USER.value

        code, body, _ = _http_request(
            f"{base}/api/surfaces/tile-1/take-control", method="POST", headers=headers
        )
        assert code == 200
        assert json.loads(body)["status"] == SurfaceStatus.HUMAN_CONTROL.value

        code, body, _ = _http_request(f"{base}/api/surfaces/tile-1/resume", method="POST", headers=headers)
        assert code == 200
        assert json.loads(body)["status"] == SurfaceStatus.RUNNING.value

        # Unknown surface -> 404
        code, _, _ = _http_request(f"{base}/api/surfaces/does-not-exist/pause", method="POST", headers=headers)
        assert code == 404


# ---------------------------------------------------------------------------
# 5. Cellular CLI command (hands-swarm)
# ---------------------------------------------------------------------------


def test_hands_swarm_cli_command_discovery_and_subcommands(capsys: pytest.CaptureFixture[str]) -> None:
    metadata = scan_command_metadata()
    assert "hands-swarm" in metadata

    spec = get_command_spec("hands-swarm")
    assert spec is not None
    assert spec.dispatch is not None

    # status --json
    rc = spec.dispatch(["status", "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    status_data = json.loads(out)
    assert "action" in status_data or "decision" in status_data or "governor" in status_data

    # run --surfaces 4 --kind mixed --json
    rc = spec.dispatch(["run", "--surfaces", "4", "--kind", "mixed", "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    run_data = json.loads(out)
    assert run_data["surface_count"] == 4
    kinds = {s["kind"] for s in run_data["surfaces"]}
    assert kinds == {SurfaceKind.HDESK.value, SurfaceKind.BROWSER_TAB_GROUP.value}
    assert all(s["status"] == SurfaceStatus.COMPLETED.value for s in run_data["surfaces"])

    # mosaic --once --surfaces 2 --json
    rc = spec.dispatch(["mosaic", "--once", "--surfaces", "2", "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    mosaic_data = json.loads(out)
    assert "127.0.0.1" in mosaic_data["url"]
    assert mosaic_data["surface_count"] == 2
