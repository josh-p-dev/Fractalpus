"""Behavioral tests for Crucible C1 Axis-B P1/P2 fixes (#2261)."""

from __future__ import annotations

import argparse
import builtins
import inspect
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
)
from fractalpus.commands import gh_browser_farm_cmd, gh_cerebellum_daemon_cmd, gh_screenspot_cmd
from fractalpus.ghost_hands.browser_farm_v2 import (
    RealBrowserBridgeBackend,
    TabJob,
)
from fractalpus.ghost_hands.cerebellum_daemon import (
    HostedJevDriftResolverAdapter,
    _extract_anchor_patch_from_jev_decision,
)
from fractalpus.ghost_hands.errors import PermissionDeniedError
from fractalpus.ghost_hands.real_browser_bridge import (
    DiscoveredCDPEndpoint,
    UserBrowserSession,
    acquire_real_browser,
)
from fractalpus.ghost_hands.zero_axtree_gauntlet import (
    EXECUTION_MODE_LIVE_HDESK_VERIFIED,
    EXECUTION_MODE_SIMULATED_IN_MEMORY,
    PROVENANCE_LIVE_HDESK,
    PROVENANCE_SYNTHETIC_HEADLESS,
    ZeroAxTreeGauntlet,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    BrowserAnchor,
    CompiledPlaybook,
    DesktopAnchor,
    DriftSignal,
    TrajectoryStep,
)


# ---------------------------------------------------------------------------
# 1. RealBrowserBridgeBackend & gh-browser-farm CLI fixes
# ---------------------------------------------------------------------------


def test_real_browser_bridge_backend_calls_valid_acquire_signature_and_wraps_persistent_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify RealBrowserBridgeBackend only passes valid acquire_real_browser kwargs,
    wraps PersistentSwarmBrowser into UserBrowserSession, and closes browser cleanly.
    """
    valid_params = set(inspect.signature(acquire_real_browser).parameters.keys())
    captured_kwargs: dict[str, Any] = {}
    browser_closed = {"closed": False}

    class _FakePersistentBrowser:
        http_url = "http://127.0.0.1:9333"
        browser_ws_url = "ws://127.0.0.1:9333/devtools/browser/test-token"
        browser_name = "chrome"
        port = 9333
        profile_dir = Path("/tmp/fake-profile")

        def close(self) -> None:
            browser_closed["closed"] = True

    def _fake_acquire(**kwargs: Any) -> Any:
        assert set(kwargs.keys()).issubset(valid_params), (
            f"Unexpected kwargs passed to acquire_real_browser: {set(kwargs.keys()) - valid_params}"
        )
        captured_kwargs.update(kwargs)
        return _FakePersistentBrowser()

    monkeypatch.setattr("fractalpus.ghost_hands.browser_farm_v2.acquire_real_browser", _fake_acquire)

    backend = RealBrowserBridgeBackend(
        mode="persistent_profile",
        profile_dir="/tmp/fake-profile",
        tab_group_name="Crucible C1",
        tab_group_color="blue",
        timeout_s=12.0,
    )
    session = backend._ensure_session()
    assert isinstance(session, UserBrowserSession)
    assert session.http_url == "http://127.0.0.1:9333"
    assert session.browser_ws_url == "ws://127.0.0.1:9333/devtools/browser/test-token"
    assert session.tab_group_name == "Crucible C1"
    assert session.tab_group_color == "blue"
    assert captured_kwargs["mode"] == "persistent_profile"
    assert captured_kwargs["allow_live_browser_attach"] is False

    # Teardown must close the underlying PersistentSwarmBrowser cleanly
    backend.close()
    assert browser_closed["closed"] is True
    assert backend._browser is None
    assert backend._session is None


def test_real_browser_bridge_backend_applies_tab_group_on_user_session_and_enforces_attach_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """attach_user without allow_live_browser_attach=True fails closed; with opt-in wraps cleanly."""
    backend_denied = RealBrowserBridgeBackend(mode="attach_user", allow_live_browser_attach=False)
    with pytest.raises(PermissionDeniedError):
        backend_denied._ensure_session()

    ep = DiscoveredCDPEndpoint(
        browser_name="chrome",
        port=9222,
        http_url="http://127.0.0.1:9222",
        browser_ws_url="ws://127.0.0.1:9222/devtools/browser/user-session",
    )
    user_session = UserBrowserSession(endpoint=ep, initial_user_target_ids=("user-tab-1",))

    def _fake_acquire(**kwargs: Any) -> UserBrowserSession:
        assert kwargs["allow_live_browser_attach"] is True
        return user_session

    monkeypatch.setattr("fractalpus.ghost_hands.browser_farm_v2.acquire_real_browser", _fake_acquire)

    backend_allowed = RealBrowserBridgeBackend(
        mode="attach_user",
        allow_live_browser_attach=True,
        tab_group_name="Swarm Lane",
        tab_group_color="green",
    )
    session = backend_allowed._ensure_session()
    assert session is user_session
    assert session.tab_group_name == "Swarm Lane"
    assert session.tab_group_color == "green"
    assert "user-tab-1" in backend_allowed.protected_user_target_ids
    backend_allowed.close()


def test_gh_browser_farm_cli_parses_allow_live_browser_attach_and_closes_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    gh_browser_farm_cmd.register_parser(sub)
    args = parser.parse_args(
        [
            "gh-browser-farm",
            "--mode",
            "persistent-profile",
            "--urls",
            "http://127.0.0.1:8080/a",
            "--allow-live-browser-attach",
            "--json",
        ]
    )
    assert args.allow_live_browser_attach is True

    lifecycle = {"aclose": 0, "close": 0, "attach_flag": None}

    class _StubRealBackend:
        def __init__(self, **kwargs: Any) -> None:
            lifecycle["attach_flag"] = kwargs.get("allow_live_browser_attach")

        async def execute_tab(self, job: TabJob) -> Any:
            raise RuntimeError("boom-during-batch")

        async def reconnect(self) -> None:
            return None

        async def close_swarm_tab(self, target_id: str) -> None:
            return None

        async def aclose(self) -> None:
            lifecycle["aclose"] += 1

        def close(self) -> None:
            lifecycle["close"] += 1

    monkeypatch.setattr(gh_browser_farm_cmd, "RealBrowserBridgeBackend", _StubRealBackend)
    payload = gh_browser_farm_cmd._run_farm_cli(args)
    assert payload["failed_count"] == 1
    assert lifecycle["attach_flag"] is True
    assert lifecycle["aclose"] == 1
    assert lifecycle["close"] == 1


# ---------------------------------------------------------------------------
# 2. gh-screenspot installed-wheel resilience (benchmarks absent)
# ---------------------------------------------------------------------------


def test_gh_screenspot_packaged_minimal_fallback_when_benchmarks_unimportable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    real_import = builtins.__import__

    def _block_benchmarks(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "benchmarks" or name.startswith("benchmarks."):
            raise ModuleNotFoundError("No module named 'benchmarks'", name="benchmarks")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_benchmarks)

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    gh_screenspot_cmd.register_parser(sub)

    out_file = tmp_path / "screenspot_receipt.json"
    args_json = parser.parse_args(
        [
            "gh-screenspot",
            "--mode",
            "synthetic",
            "--dpi",
            "1.0,1.5",
            "--format",
            "json",
            "--output",
            str(out_file),
        ]
    )
    rc = gh_screenspot_cmd.cmd_gh_screenspot(args_json)
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["runner_origin"] == "packaged_minimal_fallback"
    assert report["provenance"] == "synthetic_offline"
    assert report["live_verified"] is False
    assert report["hosted_jev_model"] == HOSTED_JEV_MODEL_ID
    assert report["hosted_jev_endpoint"] == HOSTED_JEV_ENDPOINT
    assert report["tasks_total"] >= 2
    assert report["overall_hit_at_1"] > 0.0
    assert out_file.is_file()

    # Markdown output path
    args_md = parser.parse_args(
        ["gh-screenspot", "--mode", "synthetic", "--dpi", "1.0", "--format", "markdown"]
    )
    rc_md = gh_screenspot_cmd.cmd_gh_screenspot(args_md)
    assert rc_md == 0
    md_out = capsys.readouterr().out
    assert "packaged_minimal_fallback" in md_out

    # Invalid DPI returns exit code 2
    args_bad = parser.parse_args(["gh-screenspot", "--dpi", "0.0"])
    rc_bad = gh_screenspot_cmd.cmd_gh_screenspot(args_bad)
    assert rc_bad == 2


def test_gh_screenspot_subprocess_wheel_mode_without_benchmarks_on_sys_path(tmp_path: Path) -> None:
    """Verify gh-screenspot runs cleanly even when benchmarks is blocked and PYTHONPATH=''."""
    repo_root = Path(__file__).resolve().parent.parent
    code = (
        "import argparse, builtins, sys\n"
        f"sys.path.insert(0, {str(repo_root)!r})\n"
        "real_imp = builtins.__import__\n"
        "def _blk(n, *a, **kw):\n"
        "    if n == 'benchmarks' or n.startswith('benchmarks.'):\n"
        "        raise ModuleNotFoundError('No module named benchmarks', name='benchmarks')\n"
        "    return real_imp(n, *a, **kw)\n"
        "builtins.__import__ = _blk\n"
        "from fractalpus.commands import gh_screenspot_cmd\n"
        "p = argparse.ArgumentParser()\n"
        "sub = p.add_subparsers(dest='cmd')\n"
        "gh_screenspot_cmd.register_parser(sub)\n"
        "args = p.parse_args(['gh-screenspot', '--mode', 'synthetic', '--dpi', '1.0', '--format', 'json'])\n"
        "raise SystemExit(gh_screenspot_cmd.cmd_gh_screenspot(args))\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["runner_origin"] == "packaged_minimal_fallback"
    assert payload["live_verified"] is False


# ---------------------------------------------------------------------------
# 3. ZeroAxTreeGauntlet fail-closed provenance honesty
# ---------------------------------------------------------------------------


def test_zero_axtree_gauntlet_never_inflates_provenance_for_in_memory_simulation(
    tmp_path: Path,
) -> None:
    defects_path = tmp_path / ".ops" / "defects" / "gauntlet.jsonl"
    artifacts_dir = tmp_path / ".ops" / "captures" / "gauntlet"

    # Case A: live_hdesk requested, but probe fails / unavailable -> MUST fail closed
    def _failing_probe(_art_dir: Path) -> dict[str, Any]:
        return {
            "available": False,
            "hdesk_handle": 0,
            "hdesk_closed": False,
            "capture_backend": "win32_hdesk",
            "frame_sha256": "",
            "capture_latency_ms": 1.2,
            "fallback_reason": "create_desktop_failed",
        }

    gauntlet_fallback = ZeroAxTreeGauntlet(
        mode=PROVENANCE_LIVE_HDESK,
        defects_jsonl=defects_path,
        artifacts_dir=artifacts_dir,
        live_hdesk_probe=_failing_probe,
    )
    report_fallback = gauntlet_fallback.run()
    assert report_fallback.requested_mode == PROVENANCE_LIVE_HDESK
    assert report_fallback.provenance == PROVENANCE_SYNTHETIC_HEADLESS
    assert report_fallback.execution_mode == EXECUTION_MODE_SIMULATED_IN_MEMORY
    assert report_fallback.live_verified is False
    assert report_fallback.live_hdesk_receipt is not None
    assert report_fallback.live_hdesk_receipt["available"] is False
    assert report_fallback.live_hdesk_receipt["fallback_reason"] == "create_desktop_failed"
    assert all(s.provenance == PROVENANCE_SYNTHETIC_HEADLESS for s in report_fallback.scenarios)
    assert all(
        s.telemetry.get("execution_mode") == EXECUTION_MODE_SIMULATED_IN_MEMORY
        for s in report_fallback.scenarios
    )

    # Case B: probe claims available=True but missing closed handle or sha -> still fails closed!
    def _incomplete_probe(_art_dir: Path) -> dict[str, Any]:
        return {
            "available": True,
            "hdesk_handle": 42,
            "hdesk_closed": False,
            "frame_sha256": "",
        }

    gauntlet_incomplete = ZeroAxTreeGauntlet(
        mode=PROVENANCE_LIVE_HDESK,
        defects_jsonl=defects_path,
        artifacts_dir=artifacts_dir,
        live_hdesk_probe=_incomplete_probe,
    )
    report_incomplete = gauntlet_incomplete.run()
    assert report_incomplete.provenance == PROVENANCE_SYNTHETIC_HEADLESS
    assert report_incomplete.live_verified is False

    # Case C: genuine measurable Win32 HDESK receipt -> live_hdesk_verified
    def _verified_probe(_art_dir: Path) -> dict[str, Any]:
        return {
            "available": True,
            "desktop_name": "FractalpusGauntlet_test",
            "hdesk_handle": 123456,
            "hdesk_closed": True,
            "capture_backend": "win32_hdesk_zero_uia_canvas",
            "frame_sha256": "a" * 64,
            "capture_latency_ms": 215.4,
            "fallback_reason": None,
        }

    gauntlet_live = ZeroAxTreeGauntlet(
        mode=PROVENANCE_LIVE_HDESK,
        defects_jsonl=defects_path,
        artifacts_dir=artifacts_dir,
        live_hdesk_probe=_verified_probe,
    )
    report_live = gauntlet_live.run()
    assert report_live.requested_mode == PROVENANCE_LIVE_HDESK
    assert report_live.provenance == PROVENANCE_LIVE_HDESK
    assert report_live.execution_mode == EXECUTION_MODE_LIVE_HDESK_VERIFIED
    assert report_live.live_verified is True
    assert report_live.live_hdesk_receipt is not None
    assert report_live.live_hdesk_receipt["hdesk_handle"] == 123456
    assert report_live.live_hdesk_receipt["hdesk_closed"] is True
    assert all(s.provenance == PROVENANCE_LIVE_HDESK for s in report_live.scenarios)
    assert all(
        s.telemetry.get("execution_mode") == EXECUTION_MODE_LIVE_HDESK_VERIFIED
        for s in report_live.scenarios
    )


# ---------------------------------------------------------------------------
# 4. gh-cerebellum argparse precedence & Hosted Jev drift healing
# ---------------------------------------------------------------------------


def test_gh_cerebellum_state_dir_and_json_flag_precedence() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    gh_cerebellum_daemon_cmd.register_parser(sub)

    # Parent flags BEFORE subcommand must NOT be clobbered by subparser defaults
    a1 = parser.parse_args(["gh-cerebellum", "--state-dir", "/tmp/parent_dir", "--json", "record-demo"])
    assert a1.state_dir == "/tmp/parent_dir"
    assert a1.json is True

    # Subcommand flags AFTER subcommand work cleanly
    a2 = parser.parse_args(["gh-cerebellum", "distill", "--state-dir", "/tmp/sub_dir", "--json"])
    assert a2.state_dir == "/tmp/sub_dir"
    assert a2.json is True

    # Both parent and subcommand specified -> subcommand wins
    a3 = parser.parse_args(
        [
            "gh-cerebellum",
            "--state-dir",
            "/tmp/parent_dir",
            "replay",
            "--state-dir",
            "/tmp/override_dir",
            "--playbook-id",
            "pb-123",
        ]
    )
    assert a3.state_dir == "/tmp/override_dir"
    assert a3.json is False

    # Parent --json preserved when subcommand omits --json
    a4 = parser.parse_args(["gh-cerebellum", "--json", "status"])
    assert a4.json is True
    assert a4.state_dir is None


def test_hosted_jev_drift_resolver_extracts_patch_from_decision_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    step = TrajectoryStep(
        step_index=0,
        modality="browser",
        action="navigate",
        params={"url": "http://localhost:3000/search"},
        browser_anchor=BrowserAnchor(
            url_pattern="http://localhost:3000/search",
            css_selector="#results",
            ax_role="region",
            ax_name="Search Results",
            pixel_hash_anchor="a1b2c3d4e5f60708",
            max_pixel_hamming=4,
        ),
    )
    playbook = CompiledPlaybook(
        playbook_id="pb-test-drift",
        workflow_name="demo_search",
        version=1,
        steps=[step],
    )
    signal = DriftSignal(
        playbook_id="pb-test-drift",
        playbook_version=1,
        step_index=0,
        modality="browser",
        drift_kind="pixel_hash_delta",
        reason="pixel hash drifted",
        expected_anchor={"pixel_hash_anchor": "a1b2c3d4e5f60708", "url_pattern": "http://localhost:3000/search"},
        observed_state={
            "observed_pixel_hash": "ffffffffffffffff",
            "observed_url": "http://localhost:3000/search",
        },
        pixel_hamming_distance=32,
    )

    monkeypatch.setenv("JEV_API_KEY", "test-key-present")

    # 1. Affirmative calibrated noul dict -> derives anchor_patch from observed_state
    fake_affirmed = SimpleNamespace(
        status="ok",
        answer={"drift_anchor_ok": {"noul": 0.92}},
        input_tokens=120,
        output_tokens=15,
        call_id="jev-call-affirm-1",
        answered_model=HOSTED_JEV_MODEL_ID,
        latency_ms=42.0,
    )
    monkeypatch.setattr("fractalpus.jev_adapter.ask_pack", lambda *a, **kw: fake_affirmed)

    resolver = HostedJevDriftResolverAdapter(grounding_cascade=None)
    res_ok = resolver(signal, step, playbook)
    assert res_ok.resolved is True
    assert res_ok.patched_step is not None
    assert res_ok.patched_step.browser_anchor.pixel_hash_anchor == "ffffffffffffffff"
    assert "pixel_hash_anchor" in res_ok.patch_diff
    assert res_ok.jev_call_id == "jev-call-affirm-1"

    # 2. Explicit anchor_patch in decision.answer -> applied directly
    fake_explicit = SimpleNamespace(
        status="ok",
        answer={"anchor_patch": {"pixel_hash_anchor": "1122334455667788", "css_selector": "#results-v2"}},
        input_tokens=110,
        output_tokens=20,
        call_id="jev-call-explicit-2",
        answered_model=HOSTED_JEV_MODEL_ID,
        latency_ms=38.0,
    )
    monkeypatch.setattr("fractalpus.jev_adapter.ask_pack", lambda *a, **kw: fake_explicit)
    res_exp = resolver(signal, step, playbook)
    assert res_exp.resolved is True
    assert res_exp.patched_step is not None
    assert res_exp.patched_step.browser_anchor.pixel_hash_anchor == "1122334455667788"
    assert res_exp.patched_step.browser_anchor.css_selector == "#results-v2"

    # 3. Negative noul verdict -> fails closed with hosted_jev_rejected_drift_match
    fake_reject = SimpleNamespace(
        status="ok",
        answer={"drift_anchor_ok": {"noul": 0.12}},
        input_tokens=100,
        output_tokens=10,
        call_id="jev-call-reject-3",
        answered_model=HOSTED_JEV_MODEL_ID,
        latency_ms=31.0,
    )
    monkeypatch.setattr("fractalpus.jev_adapter.ask_pack", lambda *a, **kw: fake_reject)
    res_rej = resolver(signal, step, playbook)
    assert res_rej.resolved is False
    assert res_rej.reason == "hosted_jev_rejected_drift_match"

    # 4. Desktop step anchor extraction helper directly
    desk_step = TrajectoryStep(
        step_index=1,
        modality="desktop",
        action="click",
        params={"label": "Save"},
        desktop_anchor=DesktopAnchor(
            window_title_pattern="Editor",
            process_name="editor.exe",
            uia_automation_id="btn-save",
            uia_name="Save",
            uia_control_type="Button",
            pixel_hash_anchor="0011223344556677",
        ),
    )
    desk_signal = DriftSignal(
        playbook_id="pb-test-drift",
        playbook_version=1,
        step_index=1,
        modality="desktop",
        drift_kind="pixel_hash_delta",
        reason="theme changed",
        expected_anchor={"pixel_hash_anchor": "0011223344556677"},
        observed_state={"observed_pixel_hash": "9988776655443322"},
    )
    patch, reason = _extract_anchor_patch_from_jev_decision(
        SimpleNamespace(answer={"drift_anchor_ok": True}),
        step=desk_step,
        signal=desk_signal,
    )
    assert patch == {"pixel_hash_anchor": "9988776655443322"}
    assert reason == "hosted_jev_noul_affirmed_anchor_patch"
