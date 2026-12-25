"""Comprehensive unit & integration tests for GH-4 Ghost Hands CLI, hooks, and autonomic bootstrap.

Covers:
1. ``fractalpus/cul/autonomic_bootstrap.py`` readiness probe, <15ms latency, 30s cache,
   instantaneous kill-switch invalidation, uninitialized-repo safety, exact hints,
   full Tier A/B policy matrix, delegated TierPolicy, desktop/browser/universal dispatch,
   and loopback CDP attach (closed + live ephemeral HTTP server).
2. ``hooks/session_start.py`` and ``hooks/pcp_recovery_hook.py`` Ghost Hands hint injection,
   kill-switch parity, opt-out env guard, MAX_PCP_CHARS budget, zero normal-turn leak,
   W6-2 #1663 dead-PID bus-watch pruning, and clean subprocess runs with stripped PYTHONPATH.
3. Top-level ``fractalpus hands`` CLI across BOTH ``fractalpus.cli.main`` and
   ``scripts/fractalpus_cli.py`` (loaded via ``load_plugin_script``), fast-path isolation,
   exit-code contract (0 vs 2), and ``scripts/check_public_hygiene.py`` parity.
"""

from __future__ import annotations

import contextlib
import http.server
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import types
from typing import Any

import pytest

from fractalpus._paths import load_plugin_script
from fractalpus import cli as pkg_cli
from fractalpus.cul import autonomic_bootstrap as ab

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "hooks"
HYGIENE_SCRIPT = REPO_ROOT / "scripts" / "check_public_hygiene.py"


def _load_module_from_path(name: str, path: Path) -> Any:
    """Load a Python module from *path* without mutating ``sys.path``."""
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None, f"Failed to create spec for {path}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return mod


def _get_closed_loopback_port() -> int:
    """Return a guaranteed-closed ephemeral TCP port on 127.0.0.1."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    finally:
        sock.close()
    return port


@contextlib.contextmanager
def _fake_cdp_server(
    *,
    browser_version: str = "Chrome/135.0.7000.0",
    ws_path: str = "/devtools/browser/test-id",
) -> Any:
    """Start an ephemeral loopback HTTP server serving ``/json/version`` on ``127.0.0.1:0``."""

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/json/version":
                port = self.server.server_port  # type: ignore[attr-defined]
                body = json.dumps(
                    {
                        "Browser": browser_version,
                        "Protocol-Version": "1.3",
                        "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}{ws_path}",
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(server.server_port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port, f"ws://127.0.0.1:{port}{ws_path}", browser_version
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _stripped_pythonpath_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["FRACTALPUS_NO_AUTO_PLUGIN_SYNC"] = "1"
    if extra:
        env.update(extra)
    return env


def _spawn_dead_pid() -> int:
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", "pass"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    proc.wait(timeout=10)
    return int(proc.pid)


def _init_ops_repo(tmp_path: Path, *, name: str = "demo_repo") -> Path:
    root = tmp_path / name
    ops = root / ".ops"
    (ops / "pcp").mkdir(parents=True, exist_ok=True)
    (ops / "CURRENT.md").write_text("# Current Mission\nShip GH-4 cleanly.\n", encoding="utf-8")
    (ops / "MISSION.json").write_text(
        json.dumps(
            {
                "status": "active",
                "scope_repo": ".",
                "revision": 1,
                "authorized_by": "human",
                "superseded_by": None,
                "updated_utc": "2026-12-25T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    (ops / "pcp" / "project.md").write_text(
        "## Project Overlay — Test\n- Keep things deterministic.\n",
        encoding="utf-8",
    )
    return root


def _load_cli_entrypoints() -> dict[str, Any]:
    return {
        "pkg_cli": pkg_cli.main,
        "script_cli": load_plugin_script("fractalpus_cli").main,
    }


def _invoke_cli(
    entry_main: Any,
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, str, str]:
    rc = 0
    try:
        rc = int(entry_main(argv))
    except SystemExit as exc:
        rc = 0 if exc.code is None else (int(exc.code) if isinstance(exc.code, int) else 1)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


# ---------------------------------------------------------------------------
# 1. fractalpus/cul/autonomic_bootstrap.py
# ---------------------------------------------------------------------------


def test_probe_schema_and_universal_surface_order(tmp_path: Path) -> None:
    closed_port = _get_closed_loopback_port()
    res = ab.probe_ghost_hands_readiness(
        repo_root=tmp_path,
        use_cache=False,
        cdp_host="127.0.0.1",
        cdp_port=closed_port,
        probe_cdp_socket=True,
    )
    required_keys = {
        "schema_version",
        "probed_utc",
        "probed_epoch",
        "probe_ms",
        "from_cache",
        "ready",
        "universal_surface_order",
        "hint",
        "desktop",
        "browser",
        "modules",
        "authority",
    }
    assert required_keys.issubset(res.keys())
    assert res["schema_version"] == ab.PROBE_SCHEMA_VERSION
    assert isinstance(res["probed_utc"], str) and res["probed_utc"].endswith("Z")
    assert isinstance(res["probed_epoch"], (int, float))
    assert isinstance(res["probe_ms"], (int, float))
    assert res["from_cache"] is False
    assert res["ready"] is True
    assert res["universal_surface_order"] == ["desktop", "browser"]
    assert res["hint"] == ab.GHOST_HANDS_READY_HINT
    assert res["desktop"]["tiers"] == list(ab.VALID_DESKTOP_TIERS)
    assert res["browser"]["cdp_live"] is False
    assert res["browser"]["cdp_port"] == closed_port
    assert isinstance(res["modules"], dict) and len(res["modules"]) > 0
    assert res["authority"]["kill_switch_engaged"] is False


def test_probe_latency_cold_and_warm_under_15ms(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True)
    closed_port = _get_closed_loopback_port()
    # One-time filesystem warmup to eliminate unrelated cold-FS jitter on CI runners.
    ab.probe_ghost_hands_readiness(
        repo_root=tmp_path,
        use_cache=False,
        cdp_port=closed_port,
        probe_cdp_socket=False,
        write_cache=False,
    )

    cold_no_sock = ab.probe_ghost_hands_readiness(
        repo_root=tmp_path,
        use_cache=False,
        cdp_port=closed_port,
        probe_cdp_socket=False,
        write_cache=True,
    )
    assert cold_no_sock["from_cache"] is False
    assert cold_no_sock["probe_ms"] < 15.0, f"cold no-socket probe_ms={cold_no_sock['probe_ms']}"

    cold_with_sock = ab.probe_ghost_hands_readiness(
        repo_root=tmp_path,
        use_cache=False,
        cdp_host="127.0.0.1",
        cdp_port=closed_port,
        probe_cdp_socket=True,
        write_cache=True,
    )
    assert cold_with_sock["from_cache"] is False
    assert cold_with_sock["browser"]["cdp_live"] is False
    assert cold_with_sock["probe_ms"] < 15.0, f"cold socket probe_ms={cold_with_sock['probe_ms']}"

    warm = ab.probe_ghost_hands_readiness(
        repo_root=tmp_path,
        use_cache=True,
        cdp_host="127.0.0.1",
        cdp_port=closed_port,
        probe_cdp_socket=True,
    )
    assert warm["from_cache"] is True
    assert warm["probe_ms"] < 15.0, f"warm probe_ms={warm['probe_ms']}"


def test_probe_cache_ttl_and_kill_switch_invalidation(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    cache_path = tmp_path / ab.PROBE_CACHE_REL_PATH
    ks_path = ops_dir / "cul_kill_switch"
    closed_port = _get_closed_loopback_port()

    fresh = ab.probe_ghost_hands_readiness(
        repo_root=tmp_path,
        use_cache=True,
        cdp_port=closed_port,
        probe_cdp_socket=False,
    )
    assert fresh["from_cache"] is False
    assert cache_path.is_file()

    warm = ab.probe_ghost_hands_readiness(
        repo_root=tmp_path,
        use_cache=True,
        cdp_port=closed_port,
        probe_cdp_socket=False,
    )
    assert warm["from_cache"] is True
    assert warm["ready"] is True
    assert warm["hint"] == ab.GHOST_HANDS_READY_HINT

    # Instant kill-switch flip even when reading from warm cache.
    ks_path.write_text("pause\n", encoding="utf-8")
    paused = ab.probe_ghost_hands_readiness(
        repo_root=tmp_path,
        use_cache=True,
        cdp_port=closed_port,
        probe_cdp_socket=False,
    )
    assert paused["from_cache"] is True
    assert paused["authority"]["kill_switch_engaged"] is True
    assert paused["ready"] is False
    assert paused["hint"] == ab.GHOST_HANDS_KILL_SWITCH_HINT

    # Instant restore on kill-switch deletion.
    ks_path.unlink()
    restored = ab.probe_ghost_hands_readiness(
        repo_root=tmp_path,
        use_cache=True,
        cdp_port=closed_port,
        probe_cdp_socket=False,
    )
    assert restored["from_cache"] is True
    assert restored["authority"]["kill_switch_engaged"] is False
    assert restored["ready"] is True
    assert restored["hint"] == ab.GHOST_HANDS_READY_HINT

    # TTL expiry via backdated probed_epoch > 30s.
    cached_obj = json.loads(cache_path.read_text(encoding="utf-8"))
    cached_obj["probed_epoch"] = time.time() - (ab.PROBE_CACHE_TTL_SECONDS + 5.0)
    cache_path.write_text(json.dumps(cached_obj), encoding="utf-8")
    expired_default = ab.probe_ghost_hands_readiness(
        repo_root=tmp_path,
        use_cache=True,
        cdp_port=closed_port,
        probe_cdp_socket=False,
    )
    assert expired_default["from_cache"] is False

    # Tiny cache_ttl_s forces refresh immediately.
    time.sleep(0.02)
    expired_tiny = ab.probe_ghost_hands_readiness(
        repo_root=tmp_path,
        use_cache=True,
        cache_ttl_s=0.001,
        cdp_port=closed_port,
        probe_cdp_socket=False,
    )
    assert expired_tiny["from_cache"] is False


def test_uninitialized_repo_never_creates_ops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_GHOST_HANDS_HINT", raising=False)
    closed_port = _get_closed_loopback_port()
    res = ab.probe_ghost_hands_readiness(
        repo_root=tmp_path,
        use_cache=True,
        cdp_port=closed_port,
        probe_cdp_socket=False,
    )
    assert res["ready"] is True
    assert not (tmp_path / ".ops").exists()
    hint = ab.format_ghost_hands_hint(tmp_path, use_cache=True, probe_cdp_socket=False)
    assert hint == ab.GHOST_HANDS_READY_HINT
    assert not (tmp_path / ".ops").exists()


def test_ready_hint_exact_ordering_and_opt_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    expected = (
        "[GHOST HANDS READY] fractalpus hands (desktop|act|browse|status) | "
        "ANY OS App/GUI (Real Mouse+Keyboard across Isolated HDESKs / Virtual Desktops 2..N / Co-Pilot) "
        "+ Parallel Real Browsers | Tier-A auto / Tier-B human-gated"
    )
    assert ab.GHOST_HANDS_READY_HINT == expected

    idx_desktop = expected.index("ANY OS App/GUI")
    idx_mkb = expected.index("Real Mouse+Keyboard")
    idx_hdesk = expected.index("Isolated HDESKs")
    idx_vd = expected.index("Virtual Desktops 2..N")
    idx_copilot = expected.index("Co-Pilot")
    idx_browsers = expected.index("Parallel Real Browsers")
    assert idx_desktop < idx_mkb < idx_hdesk < idx_vd < idx_copilot < idx_browsers
    assert "Tier-A auto / Tier-B human-gated" in expected

    monkeypatch.setenv("FRACTALPUS_DISABLE_GHOST_HANDS_HINT", "1")
    assert ab.format_ghost_hands_hint(tmp_path) == ""


@pytest.mark.parametrize("tier", ["isolated_hdesk", "watchable_vd"])
@pytest.mark.parametrize("action", ["click", "type", "launch", "capture"])
def test_policy_tier_a_desktop_isolated_and_vd(tmp_path: Path, tier: str, action: str) -> None:
    pol = ab.evaluate_hands_policy(
        action,
        "notepad.exe",
        surface="desktop",
        desktop_tier=tier,
        repo_root=tmp_path,
    )
    assert pol["tier"] == "TIER_A"
    assert pol["allowed"] is True
    assert pol["requires_human_handoff"] is False


@pytest.mark.parametrize("action", ["click", "type", "launch", "capture"])
def test_policy_tier_a_desktop_armed_copilot(tmp_path: Path, action: str) -> None:
    pol = ab.evaluate_hands_policy(
        action,
        "figma",
        surface="desktop",
        desktop_tier="foreground_copilot",
        repo_root=tmp_path,
        context={"copilot_armed": True},
    )
    assert pol["tier"] == "TIER_A"
    assert pol["allowed"] is True
    assert pol["requires_human_handoff"] is False


@pytest.mark.parametrize("action", ["browse", "read", "research", "screenshot"])
def test_policy_tier_a_browser_and_local_staging_mutations(tmp_path: Path, action: str) -> None:
    pol_ext = ab.evaluate_hands_policy(
        action,
        "https://docs.python.org/3/",
        surface="browser",
        repo_root=tmp_path,
    )
    assert pol_ext["tier"] == "TIER_A"
    assert pol_ext["allowed"] is True

    for local_url in ("http://localhost:8080/form", "https://staging.example.com/demo"):
        pol_local = ab.evaluate_hands_policy(
            "submit_form",
            local_url,
            surface="browser",
            repo_root=tmp_path,
        )
        assert pol_local["tier"] == "TIER_A", (local_url, pol_local)
        assert pol_local["allowed"] is True


@pytest.mark.parametrize(
    ("action", "target", "context", "expected_fallback_rule", "expected_gh3_rule"),
    [
        # 1. Payments / financials
        ("checkout", "https://shop.example.com/cart", {}, "FINANCIAL_PAYMENT", "FINANCIAL_OR_PAYMENT"),
        ("payment", "https://billing.example.com", {}, "FINANCIAL_PAYMENT", "FINANCIAL_OR_PAYMENT"),
        ("stripe", "https://example.com", {}, "FINANCIAL_PAYMENT", "FINANCIAL_OR_PAYMENT"),
        ("transfer", "https://bank.example.com", {}, "FINANCIAL_PAYMENT", "FINANCIAL_OR_PAYMENT"),
        # 2. External public posts / emails on non-local targets
        ("send_email", "https://example.com/mail", {}, "EXTERNAL_PUBLIC_POST", "EXTERNAL_PUBLIC_COMMS"),
        ("post_public", "https://example.com/feed", {}, "EXTERNAL_PUBLIC_POST", "EXTERNAL_PUBLIC_COMMS"),
        ("tweet", "https://example.com/compose", {}, "EXTERNAL_PUBLIC_POST", "EXTERNAL_PUBLIC_COMMS"),
        # 3. Destructive prod deletes
        ("delete_prod", "https://prod.example.com/db", {}, "DESTRUCTIVE_DELETE", "DESTRUCTIVE_PRODUCTION_ACTION"),
        ("drop_table", "https://prod.example.com/sql", {}, "DESTRUCTIVE_DELETE", "DESTRUCTIVE_PRODUCTION_ACTION"),
        ("purge_bucket", "https://prod.example.com/s3", {}, "DESTRUCTIVE_DELETE", "DESTRUCTIVE_PRODUCTION_ACTION"),
        # 4. Auth / security mutations
        ("change_password", "https://example.com/settings", {}, "SECURITY_ACCOUNT_MUTATION", "ACCOUNT_SECURITY_MUTATION"),
        ("create_api_key", "https://example.com/tokens", {}, "SECURITY_ACCOUNT_MUTATION", "ACCOUNT_SECURITY_MUTATION"),
        ("update_2fa", "https://example.com/security", {}, "SECURITY_ACCOUNT_MUTATION", "ACCOUNT_SECURITY_MUTATION"),
        ("grant_admin", "https://example.com/roles", {}, "SECURITY_ACCOUNT_MUTATION", "ACCOUNT_SECURITY_MUTATION"),
        # 5. Login / MFA / CAPTCHA anti-bypass (EVEN on localhost!)
        ("login", "http://localhost:3000/login", {}, "AUTH_CHALLENGE_WALL", "AUTH_OR_CHALLENGE_WALL"),
        ("mfa", "http://localhost:3000/mfa", {}, "AUTH_CHALLENGE_WALL", "AUTH_OR_CHALLENGE_WALL"),
        ("captcha", "http://localhost:3000/verify", {}, "AUTH_CHALLENGE_WALL", "AUTH_OR_CHALLENGE_WALL"),
        ("turnstile", "http://localhost:3000/check", {}, "AUTH_CHALLENGE_WALL", "AUTH_OR_CHALLENGE_WALL"),
        ("click", "http://localhost:3000/app", {"captcha_detected": True}, "AUTH_CHALLENGE_WALL", "AUTH_OR_CHALLENGE_WALL"),
        ("click", "http://localhost:3000/app", {"auth_required": True}, "AUTH_CHALLENGE_WALL", "AUTH_OR_CHALLENGE_WALL"),
        # 7. Unknown external mutation -> fail-closed
        ("frobnicate_remote", "https://example.com/api", {}, "FAIL_CLOSED_UNKNOWN_MUTATION", "FAIL_CLOSED_EXTERNAL_MUTATION"),
    ],
)
def test_policy_tier_b_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    target: str,
    context: dict[str, Any],
    expected_fallback_rule: str,
    expected_gh3_rule: str,
) -> None:
    # (a) Live GH-3 TierPolicy delegation
    pol_live = ab.evaluate_hands_policy(
        action,
        target,
        surface="browser",
        repo_root=tmp_path,
        context=context,
    )
    assert pol_live["tier"] == "TIER_B", pol_live
    assert pol_live["allowed"] is False, pol_live
    assert pol_live["requires_human_handoff"] is True, pol_live
    assert pol_live["engine"] == "tier_policy", pol_live
    assert pol_live["rule_id"] == expected_gh3_rule, pol_live

    # (b) Standalone fallback
    monkeypatch.setitem(sys.modules, "fractalpus.cul.tier_policy", None)
    pol_fb = ab.evaluate_hands_policy(
        action,
        target,
        surface="browser",
        repo_root=tmp_path,
        context=context,
    )
    assert pol_fb["tier"] == "TIER_B", pol_fb
    assert pol_fb["allowed"] is False, pol_fb
    assert pol_fb["requires_human_handoff"] is True, pol_fb
    assert pol_fb["engine"] == "autonomic_bootstrap", pol_fb
    assert pol_fb["rule_id"] == expected_fallback_rule, pol_fb


def test_policy_unarmed_foreground_copilot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # (a) Live GH-3 TierPolicy delegation
    blocked_live = ab.evaluate_hands_policy(
        "click",
        "notepad.exe",
        surface="desktop",
        desktop_tier="foreground_copilot",
        repo_root=tmp_path,
    )
    assert blocked_live["tier"] == "TIER_B"
    assert blocked_live["allowed"] is False
    assert blocked_live["requires_human_handoff"] is True
    assert blocked_live["engine"] == "tier_policy"
    assert blocked_live["rule_id"] == "FOREGROUND_COPILOT_UNARMED"

    for ro_action in ("inspect", "capture", "windows", "list_windows"):
        allowed_live = ab.evaluate_hands_policy(
            ro_action,
            "notepad.exe",
            surface="desktop",
            desktop_tier="foreground_copilot",
            repo_root=tmp_path,
        )
        assert allowed_live["tier"] == "TIER_A", (ro_action, allowed_live)
        assert allowed_live["allowed"] is True
        assert allowed_live["engine"] == "tier_policy"

    # (b) Standalone fallback
    monkeypatch.setitem(sys.modules, "fractalpus.cul.tier_policy", None)
    blocked_fb = ab.evaluate_hands_policy(
        "click",
        "notepad.exe",
        surface="desktop",
        desktop_tier="foreground_copilot",
        repo_root=tmp_path,
    )
    assert blocked_fb["tier"] == "TIER_B"
    assert blocked_fb["allowed"] is False
    assert blocked_fb["requires_human_handoff"] is True
    assert blocked_fb["engine"] == "autonomic_bootstrap"
    assert blocked_fb["rule_id"] == "FOREGROUND_COPILOT_UNARMED"

    for ro_action in ("inspect", "capture", "windows", "list_windows"):
        allowed_fb = ab.evaluate_hands_policy(
            ro_action,
            "notepad.exe",
            surface="desktop",
            desktop_tier="foreground_copilot",
            repo_root=tmp_path,
        )
        assert allowed_fb["tier"] == "TIER_A", (ro_action, allowed_fb)
        assert allowed_fb["allowed"] is True
        assert allowed_fb["engine"] == "autonomic_bootstrap"


def test_policy_kill_switch_override(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    (ops / "cul_kill_switch").write_text("stop\n", encoding="utf-8")

    pol = ab.evaluate_hands_policy(
        "inspect",
        "notepad.exe",
        surface="desktop",
        desktop_tier="isolated_hdesk",
        repo_root=tmp_path,
    )
    assert pol["tier"] == "BLOCKED"
    assert pol["allowed"] is False
    assert pol["kill_switch_engaged"] is True
    assert pol["rule_id"] == "KILL_SWITCH_ENGAGED"


def test_policy_delegates_to_tier_policy_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    class _FakeTierPolicy:
        def __init__(self, repo_root: Path | None = None) -> None:
            self.repo_root = repo_root

        def evaluate(
            self,
            action: str,
            target: str = "",
            surface: str = "universal",
            desktop_tier: str = "isolated_hdesk",
        ) -> dict[str, Any]:
            calls.append(
                {
                    "action": action,
                    "target": target,
                    "surface": surface,
                    "desktop_tier": desktop_tier,
                }
            )
            return {
                "tier": "TIER_B",
                "allowed": False,
                "requires_human_handoff": True,
                "rule_id": "DELEGATED_TIER_POLICY_TEST",
                "reason": "Delegated decision.",
            }

    fake_mod = types.ModuleType("fractalpus.cul.tier_policy")
    fake_mod.TierPolicy = _FakeTierPolicy  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.cul.tier_policy", fake_mod)

    pol = ab.evaluate_hands_policy(
        "click",
        "notepad.exe",
        surface="desktop",
        desktop_tier="isolated_hdesk",
        repo_root=tmp_path,
    )
    assert len(calls) == 1
    assert pol["tier"] == "TIER_B"
    assert pol["allowed"] is False
    assert pol["rule_id"] == "DELEGATED_TIER_POLICY_TEST"
    assert pol["engine"] == "tier_policy"


def test_discover_and_capture_desktop_with_mock_delegation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Invalid tier
    bad_win = ab.discover_desktop_windows(repo_root=tmp_path, desktop_tier="bogus_tier")
    assert bad_win["ok"] is False
    assert bad_win["backend"] == "validation"

    bad_cap = ab.capture_desktop_surface(repo_root=tmp_path, desktop_tier="bogus_tier")
    assert bad_cap["ok"] is False
    assert bad_cap["backend"] == "validation"

    # Normal fallback (without desktop_matrix)
    win_fb = ab.discover_desktop_windows(repo_root=tmp_path, desktop_tier="isolated_hdesk", query="note")
    assert win_fb["ok"] is True
    assert win_fb["surface"] == "desktop"
    assert isinstance(win_fb["windows"], list)

    cap_fb = ab.capture_desktop_surface(repo_root=tmp_path, app="notepad.exe", desktop_tier="isolated_hdesk")
    assert cap_fb["ok"] is True
    assert cap_fb["surface"] == "desktop"

    # Mocked desktop_matrix delegation
    fake_dm = types.ModuleType("fractalpus.cul.desktop_matrix")

    def _discover_windows(desktop_tier: str = "", query: str = "") -> list[dict[str, Any]]:
        return [{"hwnd": "0x123", "title": "Mock Notepad", "tier": desktop_tier, "query": query}]

    def _capture_surface(app: str = "", desktop_tier: str = "", out_path: str = "") -> dict[str, Any]:
        return {"ok": True, "captured": True, "app": app, "desktop_tier": desktop_tier, "out_path": out_path}

    fake_dm.discover_windows = _discover_windows  # type: ignore[attr-defined]
    fake_dm.capture_surface = _capture_surface  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.cul.desktop_matrix", fake_dm)

    win_del = ab.discover_desktop_windows(repo_root=tmp_path, desktop_tier="watchable_vd", query="note")
    assert win_del["ok"] is True
    assert win_del["backend"] == "fractalpus.cul.desktop_matrix"
    assert win_del["windows"][0]["hwnd"] == "0x123"

    cap_del = ab.capture_desktop_surface(
        repo_root=tmp_path,
        app="notepad.exe",
        desktop_tier="watchable_vd",
        out_path="shot.png",
    )
    assert cap_del["ok"] is True
    assert cap_del["captured"] is True
    assert cap_del["backend"] == "fractalpus.cul.desktop_matrix"

    # Kill-switch blocks both
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".ops" / "cul_kill_switch").write_text("stop\n", encoding="utf-8")
    win_ks = ab.discover_desktop_windows(repo_root=tmp_path)
    assert win_ks["ok"] is False and win_ks["kill_switch_engaged"] is True
    cap_ks = ab.capture_desktop_surface(repo_root=tmp_path)
    assert cap_ks["ok"] is False and cap_ks["kill_switch_engaged"] is True


def test_dispatch_hands_desktop_and_delegation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Invalid tier
    bad = ab.dispatch_hands_desktop(app="notepad.exe", desktop_tier="invalid", repo_root=tmp_path)
    assert bad["ok"] is False and bad["backend"] == "validation"

    # Dry-run Tier A
    dry = ab.dispatch_hands_desktop(
        app="notepad.exe",
        actions=["launch", "type"],
        desktop_tier="isolated_hdesk",
        repo_root=tmp_path,
        dry_run=True,
    )
    assert dry["ok"] is True and dry["dry_run"] is True and dry["backend"] == "dry_run_plan"

    # Tier B pause
    paused = ab.dispatch_hands_desktop(
        app="wallet_app",
        actions=["checkout"],
        desktop_tier="isolated_hdesk",
        repo_root=tmp_path,
    )
    assert paused["ok"] is False and paused["paused_tier_b"] is True

    # Mocked GhostHands delegation
    fake_gh = types.ModuleType("fractalpus.cul.ghost_hands")

    class _FakeGhostHands:
        def __init__(self, repo_root: Path | None = None) -> None:
            self.repo_root = repo_root

        def desktop_do(self, app: str, actions: list[str], desktop_tier: str) -> dict[str, Any]:
            return {"ok": True, "executed": True, "app": app, "actions": actions, "desktop_tier": desktop_tier}

    fake_gh.GhostHands = _FakeGhostHands  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.cul.ghost_hands", fake_gh)

    delegated = ab.dispatch_hands_desktop(
        app="notepad.exe",
        actions=["click"],
        desktop_tier="watchable_vd",
        repo_root=tmp_path,
    )
    assert delegated["ok"] is True
    assert delegated["executed"] is True
    assert delegated["backend"] == "fractalpus.cul.ghost_hands"


def test_dispatch_hands_browse_matrix_and_delegation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Invalid mode
    bad = ab.dispatch_hands_browse(mode="turbo", repo_root=tmp_path)
    assert bad["ok"] is False and bad["backend"] == "validation"

    # Rev-28: max_tabs is dynamic unbounded (None) or any positive int; <= 0 and bool rejected cleanly
    for bad_tabs in (0, -5, True, False):
        bad_t = ab.dispatch_hands_browse(urls=["https://example.com"], max_tabs=bad_tabs, dry_run=True, repo_root=tmp_path)
        assert bad_t["ok"] is False, (bad_tabs, bad_t)
    for ok_tabs in (None, 64, 128, 256):
        ok_t = ab.dispatch_hands_browse(urls=["https://example.com"], max_tabs=ok_tabs, dry_run=True, repo_root=tmp_path)
        assert ok_t["ok"] is True, (ok_tabs, ok_t)
        assert ok_t["max_tabs"] == ok_tabs, (ok_tabs, ok_t)

    # All-Tier-B non-dry-run -> ok=False
    all_b = ab.dispatch_hands_browse(
        urls=["https://shop.example.com/checkout"],
        mode="auto",
        dry_run=False,
        repo_root=tmp_path,
    )
    assert all_b["ok"] is False
    assert all_b["paused_tier_b_count"] == 1
    assert all_b["allowed_targets"] == []
    assert all_b["paused_targets"] == ["https://shop.example.com/checkout"]

    # Mixed Tier A + Tier B per-tab isolation
    mixed = ab.dispatch_hands_browse(
        urls=["https://docs.python.org/3/", "https://shop.example.com/checkout"],
        mode="auto",
        dry_run=True,
        repo_root=tmp_path,
    )
    assert mixed["ok"] is True
    assert mixed["allowed_targets"] == ["https://docs.python.org/3/"]
    assert mixed["paused_targets"] == ["https://shop.example.com/checkout"]
    assert mixed["paused_tier_b_count"] == 1

    # Mocked ghost_hands.browse_swarm delegation
    fake_gh = types.ModuleType("fractalpus.cul.ghost_hands")

    class _FakeGHBrowse:
        def __init__(self, repo_root: Path | None = None) -> None:
            self.repo_root = repo_root

        def browse_swarm(self, urls: list[str], query: str, max_tabs: int, mode: str) -> dict[str, Any]:
            return {"ok": True, "executed": True, "urls": urls, "query": query, "max_tabs": max_tabs, "mode": mode}

    fake_gh.GhostHands = _FakeGHBrowse  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.cul.ghost_hands", fake_gh)

    gh_res = ab.dispatch_hands_browse(
        urls=["https://docs.python.org/3/", "https://shop.example.com/checkout"],
        mode="swarm",
        max_tabs=8,
        repo_root=tmp_path,
    )
    assert gh_res["ok"] is True
    assert gh_res["executed"] is True
    assert gh_res["backend"] == "fractalpus.cul.ghost_hands"
    assert gh_res["urls"] == ["https://docs.python.org/3/"]
    assert gh_res["paused_targets"] == ["https://shop.example.com/checkout"]

    # Mocked web_swarm.WebSwarmOrchestrator delegation (when ghost_hands absent)
    monkeypatch.setitem(sys.modules, "fractalpus.cul.ghost_hands", None)
    fake_ws = types.ModuleType("fractalpus.cul.web_swarm")

    class _FakeSwarm:
        def browse_swarm(self, urls: list[str], max_tabs: int, mode: str) -> dict[str, Any]:
            return {"ok": True, "executed": True, "urls": urls, "max_tabs": max_tabs, "mode": mode}

    fake_ws.WebSwarmOrchestrator = _FakeSwarm  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.cul.web_swarm", fake_ws)

    ws_res = ab.dispatch_hands_browse(urls=["https://docs.python.org/3/"], mode="swarm", repo_root=tmp_path)
    assert ws_res["ok"] is True
    assert ws_res["executed"] is True
    assert ws_res["backend"] == "fractalpus.cul.web_swarm.browse_swarm"

    # Kill-switch block
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".ops" / "cul_kill_switch").write_text("stop\n", encoding="utf-8")
    ks_res = ab.dispatch_hands_browse(urls=["https://docs.python.org/3/"], repo_root=tmp_path)
    assert ks_res["ok"] is False and ks_res["kill_switch_engaged"] is True


def test_dispatch_hands_act_routing_and_delegation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Default -> desktop
    r_default = ab.dispatch_hands_act(goal="inspect canvas", dry_run=True, repo_root=tmp_path)
    assert r_default["ok"] is True and r_default["resolved_surface"] == "desktop"

    # --app -> desktop
    r_app = ab.dispatch_hands_act(
        goal="read https://example.com",
        app="notepad.exe",
        dry_run=True,
        repo_root=tmp_path,
    )
    assert r_app["ok"] is True and r_app["resolved_surface"] == "desktop"

    # URLs / browser keywords -> browser
    r_url = ab.dispatch_hands_act(
        goal="research docs",
        urls=["https://docs.python.org/3/"],
        dry_run=True,
        repo_root=tmp_path,
    )
    assert r_url["ok"] is True and r_url["resolved_surface"] == "browser"

    r_kw = ab.dispatch_hands_act(
        goal="browse webpage docs",
        dry_run=True,
        repo_root=tmp_path,
    )
    assert r_kw["ok"] is True and r_kw["resolved_surface"] == "browser"

    # Tier B pause
    r_tier_b = ab.dispatch_hands_act(
        goal="checkout payment https://shop.example.com",
        repo_root=tmp_path,
    )
    assert r_tier_b["ok"] is False and r_tier_b["paused_tier_b"] is True

    # Mocked ghost_hands.act_universal delegation
    fake_gh = types.ModuleType("fractalpus.cul.ghost_hands")

    class _FakeGHAct:
        def __init__(self, repo_root: Path | None = None) -> None:
            self.repo_root = repo_root

        def act_universal(self, goal: str, surface: str) -> dict[str, Any]:
            return {"ok": True, "executed": True, "goal": goal, "surface": surface}

    fake_gh.GhostHands = _FakeGHAct  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.cul.ghost_hands", fake_gh)

    delegated = ab.dispatch_hands_act(goal="inspect window", repo_root=tmp_path)
    assert delegated["ok"] is True
    assert delegated["executed"] is True
    assert delegated["backend"] == "fractalpus.cul.ghost_hands"


def test_ghost_hands_gh3_signature_delegation_and_act_goal_verb_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Verify goal-verb fallback handles GH-3 fail-closed rule IDs cleanly.
    act_dry = ab.dispatch_hands_act(goal="Inspect native desktop window", dry_run=True, repo_root=tmp_path)
    assert act_dry["ok"] is True, act_dry
    assert act_dry["resolved_surface"] == "desktop"

    recorded: dict[str, Any] = {}
    fake_gh = types.ModuleType("fractalpus.cul.ghost_hands")

    class _FakeGH3Config:
        def __init__(self, repo_root: Path | str = ".") -> None:
            self.repo_root = Path(repo_root)

    class _FakeGH3:
        def __init__(self, config: _FakeGH3Config | None = None) -> None:
            recorded["config"] = config

        def desktop_do(
            self,
            app_or_hwnd: str | int,
            actions: list[str],
            desktop_tier: str | None = None,
            *,
            context: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            recorded["desktop_do"] = {
                "app_or_hwnd": app_or_hwnd,
                "actions": actions,
                "desktop_tier": desktop_tier,
                "context": context,
            }
            return {"ok": True, "executed": True}

        def browse_swarm(
            self,
            targets_or_query: str | list[str],
            max_tabs: int | None = None,
            mode: str | None = None,
        ) -> dict[str, Any]:
            recorded["browse_swarm"] = {
                "targets_or_query": targets_or_query,
                "max_tabs": max_tabs,
                "mode": mode,
            }
            return {"ok": True, "executed": True}

        def act_universal(self, goal_spec: dict[str, Any]) -> dict[str, Any]:
            recorded["act_universal"] = goal_spec
            return {"ok": True, "executed": True}

    fake_gh.GhostHandsConfig = _FakeGH3Config  # type: ignore[attr-defined]
    fake_gh.GhostHands = _FakeGH3  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.cul.ghost_hands", fake_gh)

    d_res = ab.dispatch_hands_desktop(
        app="notepad.exe",
        actions=["click"],
        desktop_tier="foreground_copilot",
        copilot_armed=True,
        repo_root=tmp_path,
    )
    assert d_res["ok"] is True and d_res["backend"] == "fractalpus.cul.ghost_hands"
    assert isinstance(recorded["config"], _FakeGH3Config)
    assert recorded["config"].repo_root == tmp_path.resolve()
    assert recorded["desktop_do"] == {
        "app_or_hwnd": "notepad.exe",
        "actions": ["click"],
        "desktop_tier": "foreground_copilot",
        "context": {"copilot_armed": True, "desktop_tier": "foreground_copilot"},
    }

    b_urls = ab.dispatch_hands_browse(
        urls=["https://docs.python.org/3/"],
        mode="swarm",
        max_tabs=6,
        repo_root=tmp_path,
    )
    assert b_urls["ok"] is True and b_urls["backend"] == "fractalpus.cul.ghost_hands"
    assert recorded["browse_swarm"] == {
        "targets_or_query": ["https://docs.python.org/3/"],
        "max_tabs": 6,
        "mode": "persistent_profile",
    }

    b_query = ab.dispatch_hands_browse(
        query="python asyncio",
        mode="attach",
        max_tabs=4,
        repo_root=tmp_path,
    )
    assert b_query["ok"] is True
    assert recorded["browse_swarm"] == {
        "targets_or_query": "python asyncio",
        "max_tabs": 4,
        "mode": "attach_user",
    }

    a_res = ab.dispatch_hands_act(
        goal="Inspect native desktop window",
        desktop_tier="watchable_vd",
        mode="auto",
        max_tabs=12,
        repo_root=tmp_path,
    )
    assert a_res["ok"] is True and a_res["backend"] == "fractalpus.cul.ghost_hands"
    assert recorded["act_universal"] == {
        "goal": "Inspect native desktop window",
        "surface": "desktop",
        "app": "",
        "urls": None,
        "desktop_tier": "watchable_os_desktop",
        "mode": "auto_dual",
        "max_tabs": 12,
        "context": {"copilot_armed": False, "desktop_tier": "watchable_os_desktop"},
    }


def test_dispatch_hands_attach_validation_closed_and_live(tmp_path: Path) -> None:
    # Rejects non-loopback host
    bad_host = ab.dispatch_hands_attach(host="example.com", port=9222, repo_root=tmp_path)
    assert bad_host["ok"] is False and bad_host["cdp_live"] is False
    assert "loopback" in bad_host["error"].lower()

    # Rejects invalid ports 0 and 70000
    for bad_port in (0, 70000):
        bad_p = ab.dispatch_hands_attach(host="127.0.0.1", port=bad_port, repo_root=tmp_path)
        assert bad_p["ok"] is False and bad_p["cdp_live"] is False

    # Closed loopback port returns cdp_live=False + launch_shortcut
    closed_port = _get_closed_loopback_port()
    closed = ab.dispatch_hands_attach(host="127.0.0.1", port=closed_port, repo_root=tmp_path)
    assert closed["ok"] is False
    assert closed["cdp_live"] is False
    assert closed["launch_shortcut"]

    # Live loopback CDP /json/version via ephemeral http.server
    with _fake_cdp_server(browser_version="Chrome/136.0.1.2") as (port, _ws_url, ver):
        live = ab.dispatch_hands_attach(host="127.0.0.1", port=port, repo_root=tmp_path)
        assert live["ok"] is True
        assert live["cdp_live"] is True
        assert live["browser_version"] == ver
        assert live["ws_debugger_url"] == f"ws://127.0.0.1:{port}/devtools/browser/<redacted>"
        assert "test-id" not in live["ws_debugger_url"]


# ---------------------------------------------------------------------------
# 2. hooks/session_start.py & hooks/pcp_recovery_hook.py
# ---------------------------------------------------------------------------


def test_session_start_hook_ghost_hands_and_watch_pruning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", "1")
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "__no_user_cfg__.json"))
    monkeypatch.delenv("FRACTALPUS_DISABLE_GHOST_HANDS_HINT", raising=False)

    ss = _load_module_from_path("_test_session_start_gh4", HOOKS_DIR / "session_start.py")

    # Non-.ops/ repo stays {} and does not create .ops/
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    assert ss.build_session_injection({"cwd": str(empty_repo)}) == {}
    assert not (empty_repo / ".ops").exists()

    # Valid .ops/MISSION.json injects exact GHOST_HANDS_READY_HINT
    root = _init_ops_repo(tmp_path, name="ss_repo")
    # Warmup then measure <15ms
    ss.build_ghost_hands_readiness_hint(root)
    t0 = time.perf_counter()
    hint = ss.build_ghost_hands_readiness_hint(root)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert hint == ab.GHOST_HANDS_READY_HINT
    assert elapsed_ms < 15.0, f"build_ghost_hands_readiness_hint took {elapsed_ms:.2f}ms"

    resp_ready = ss.build_session_injection({"cwd": str(root)})
    msg_ready = resp_ready["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert ab.GHOST_HANDS_READY_HINT in msg_ready

    # Kill-switch injects exact GHOST_HANDS_KILL_SWITCH_HINT
    ks_path = root / ".ops" / "cul_kill_switch"
    ks_path.write_text("pause\n", encoding="utf-8")
    resp_paused = ss.build_session_injection({"cwd": str(root)})
    msg_paused = resp_paused["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert ab.GHOST_HANDS_KILL_SWITCH_HINT in msg_paused
    ks_path.unlink()

    # FRACTALPUS_DISABLE_GHOST_HANDS_HINT=1 suppresses hint
    monkeypatch.setenv("FRACTALPUS_DISABLE_GHOST_HANDS_HINT", "1")
    resp_off = ss.build_session_injection({"cwd": str(root)})
    msg_off = resp_off["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert ab.GHOST_HANDS_READY_HINT not in msg_off
    assert ab.GHOST_HANDS_KILL_SWITCH_HINT not in msg_off
    monkeypatch.delenv("FRACTALPUS_DISABLE_GHOST_HANDS_HINT", raising=False)

    # Preserves W6-2 #1663 dead-PID bus-watch pruning
    dead_pid = _spawn_dead_pid()
    live_pid = os.getpid()
    watches_path = root / ".ops" / "bus_watches.json"
    watches_path.write_text(
        json.dumps(
            {
                "watches": [
                    {"id": "dead-watch", "conversation_id": "cid-dead", "status": "active", "pid": dead_pid},
                    {"id": "live-watch", "conversation_id": "cid-live", "status": "active", "pid": live_pid},
                ]
            }
        ),
        encoding="utf-8",
    )
    resp_watch = ss.build_session_injection({"cwd": str(root)})
    msg_watch = resp_watch["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "cid-live" in msg_watch
    assert "cid-dead" not in msg_watch
    remaining = json.loads(watches_path.read_text(encoding="utf-8"))["watches"]
    assert [w["id"] for w in remaining] == ["live-watch"]

    # Real subprocess with PYTHONPATH stripped
    proc = subprocess.run(
        [sys.executable, "-B", str(HOOKS_DIR / "session_start.py")],
        input=json.dumps({"cwd": str(root)}),
        text=True,
        capture_output=True,
        env=_stripped_pythonpath_env({"FRACTALPUS_USER_CONFIG": str(tmp_path / "__no_user_cfg__.json")}),
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    sub_data = json.loads(proc.stdout)
    sub_msg = sub_data["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert ab.GHOST_HANDS_READY_HINT in sub_msg


def test_pcp_recovery_hook_ghost_hands_and_watch_pruning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", "1")
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "__no_user_cfg__.json"))
    monkeypatch.delenv("FRACTALPUS_DISABLE_GHOST_HANDS_HINT", raising=False)

    pcp = _load_module_from_path("_test_pcp_recovery_gh4", HOOKS_DIR / "pcp_recovery_hook.py")
    pe = pcp._get_pcp_engine()
    max_pcp = int(getattr(pe, "MAX_PCP_CHARS", 8192))

    root = _init_ops_repo(tmp_path, name="pcp_repo")
    art = tmp_path / "art_pcp"
    tr = tmp_path / "transcript.jsonl"
    cid = "conv-gh4-pcp-1"

    pe.mint_shift_card(
        conversation_id=cid,
        level="L2",
        role="builder",
        slot="l2_gh4_test",
        parent_conversation_id="conv-l1",
        workspace_root=root,
        done_sentinel=str(root / ".ops" / "DONE.json"),
        custom_pins=["Verify GH-4 PCP recovery"],
        strict_index=True,
    )
    tr.write_text(
        json.dumps({"step_index": 1, "source": "USER", "type": "USER_INPUT", "content": "hello"}) + "\n",
        encoding="utf-8",
    )
    base_payload = {
        "conversationId": cid,
        "transcriptPath": str(tr),
        "artifactDirectoryPath": str(art),
        "cwd": str(root),
        "invocationNum": 0,
        "initialNumSteps": 2,
    }

    # Normal non-checkpoint turn returns {} in <5ms in-process (zero Ghost Hands leakage)
    pcp.handle_pre_invocation(base_payload)  # warm state file + telemetry sidecar
    pcp.handle_pre_invocation(base_payload)  # steady-state fast path
    normal_samples_ms: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        normal_res = pcp.handle_pre_invocation(base_payload)
        normal_samples_ms.append((time.perf_counter() - t0) * 1000.0)
        assert normal_res == {}
    normal_ms = min(normal_samples_ms)
    assert normal_ms < 5.0, (
        f"normal non-checkpoint turn min={normal_ms:.2f}ms samples={normal_samples_ms}"
    )

    # CHECKPOINT recovery injects exact GHOST_HANDS_READY_HINT within MAX_PCP_CHARS
    with tr.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "step_index": 10,
                    "source": "SYSTEM",
                    "type": "CHECKPOINT",
                    "status": "DONE",
                    "content": "cp-ready",
                }
            )
            + "\n"
        )
    r_ready = pcp.handle_pre_invocation(dict(base_payload, initialNumSteps=11))
    msg_ready = r_ready["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert len(msg_ready) <= max_pcp
    assert ab.GHOST_HANDS_READY_HINT in msg_ready

    # With kill-switch engaged -> exact GHOST_HANDS_KILL_SWITCH_HINT within MAX_PCP_CHARS
    ks_path = root / ".ops" / "cul_kill_switch"
    ks_path.write_text("pause\n", encoding="utf-8")
    with tr.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "step_index": 20,
                    "source": "SYSTEM",
                    "type": "CHECKPOINT",
                    "status": "DONE",
                    "content": "cp-paused",
                }
            )
            + "\n"
        )
    r_paused = pcp.handle_pre_invocation(dict(base_payload, initialNumSteps=21))
    msg_paused = r_paused["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert len(msg_paused) <= max_pcp
    assert ab.GHOST_HANDS_KILL_SWITCH_HINT in msg_paused
    ks_path.unlink()

    # FRACTALPUS_DISABLE_GHOST_HANDS_HINT=1 suppresses hint
    monkeypatch.setenv("FRACTALPUS_DISABLE_GHOST_HANDS_HINT", "1")
    with tr.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "step_index": 30,
                    "source": "SYSTEM",
                    "type": "CHECKPOINT",
                    "status": "DONE",
                    "content": "cp-off",
                }
            )
            + "\n"
        )
    r_off = pcp.handle_pre_invocation(dict(base_payload, initialNumSteps=31))
    msg_off = r_off["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert len(msg_off) <= max_pcp
    assert ab.GHOST_HANDS_READY_HINT not in msg_off
    assert ab.GHOST_HANDS_KILL_SWITCH_HINT not in msg_off
    monkeypatch.delenv("FRACTALPUS_DISABLE_GHOST_HANDS_HINT", raising=False)

    # Preserves W6-2 #1663 dead-PID bus-watch pruning
    dead_pid = _spawn_dead_pid()
    live_pid = os.getpid()
    watches_path = root / ".ops" / "bus_watches.json"
    watches_path.write_text(
        json.dumps(
            {
                "watches": [
                    {"id": "dead-watch", "conversation_id": "cid-dead", "status": "active", "pid": dead_pid},
                    {"id": "live-watch", "conversation_id": "cid-live", "status": "active", "pid": live_pid},
                ]
            }
        ),
        encoding="utf-8",
    )
    r_watch = pcp.handle_pre_invocation(dict(base_payload, initialNumSteps=32))
    msg_watch = r_watch["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "cid-live" in msg_watch
    assert "cid-dead" not in msg_watch
    remaining = json.loads(watches_path.read_text(encoding="utf-8"))["watches"]
    assert [w["id"] for w in remaining] == ["live-watch"]
    watches_path.unlink()

    # Real subprocess with PYTHONPATH stripped (normal {} and checkpoint recovery)
    env_sub = _stripped_pythonpath_env({"FRACTALPUS_USER_CONFIG": str(tmp_path / "__no_user_cfg__.json")})
    proc_norm = subprocess.run(
        [sys.executable, "-B", str(HOOKS_DIR / "pcp_recovery_hook.py")],
        input=json.dumps(dict(base_payload, initialNumSteps=33)),
        text=True,
        capture_output=True,
        env=env_sub,
        timeout=15,
        check=False,
    )
    assert proc_norm.returncode == 0, proc_norm.stderr
    assert json.loads(proc_norm.stdout) == {}

    with tr.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "step_index": 40,
                    "source": "SYSTEM",
                    "type": "CHECKPOINT",
                    "status": "DONE",
                    "content": "cp-sub",
                }
            )
            + "\n"
        )
    proc_cp = subprocess.run(
        [sys.executable, "-B", str(HOOKS_DIR / "pcp_recovery_hook.py")],
        input=json.dumps(dict(base_payload, initialNumSteps=41)),
        text=True,
        capture_output=True,
        env=env_sub,
        timeout=15,
        check=False,
    )
    assert proc_cp.returncode == 0, proc_cp.stderr
    sub_data = json.loads(proc_cp.stdout)
    sub_msg = sub_data["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert ab.GHOST_HANDS_READY_HINT in sub_msg
    assert len(sub_msg) <= max_pcp


# ---------------------------------------------------------------------------
# 3. fractalpus hands Top-Level CLI (both entrypoints) + fast-path + hygiene
# ---------------------------------------------------------------------------


_HANDS_SUBCOMMANDS = ("status", "desktop", "act", "windows", "capture", "browse", "attach", "policy")


@pytest.mark.parametrize("entry_name", ["pkg_cli", "script_cli"])
def test_hands_cli_help_lists_hands_and_all_subcommands(
    entry_name: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = _load_cli_entrypoints()[entry_name]
    rc, out, _ = _invoke_cli(entry, ["--help"], capsys)
    assert rc == 0
    assert "hands" in out

    rc, out, _ = _invoke_cli(entry, ["hands", "--help"], capsys)
    assert rc == 0
    for sub in _HANDS_SUBCOMMANDS:
        assert sub in out

    for sub in _HANDS_SUBCOMMANDS:
        rc, _, _ = _invoke_cli(entry, ["hands", sub, "--help"], capsys)
        assert rc == 0, f"{entry_name} hands {sub} --help exited {rc}"


@pytest.mark.parametrize("entry_name", ["pkg_cli", "script_cli"])
def test_hands_cli_all_8_subcommands_human_and_json(
    entry_name: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = _load_cli_entrypoints()[entry_name]
    closed_port = _get_closed_loopback_port()
    repo = str(tmp_path)

    # status: human (Universal Desktop Matrix FIRST) & JSON
    rc, out_h, _ = _invoke_cli(
        entry,
        ["hands", "status", "--repo", repo, "--port", str(closed_port), "--no-cdp-probe"],
        capsys,
    )
    assert rc == 0
    idx_desk = out_h.index("Universal Desktop Matrix")
    idx_brow = out_h.index("\nDual-Mode Real Browser:")
    assert idx_desk < idx_brow

    rc, out_j, _ = _invoke_cli(
        entry,
        ["hands", "status", "--repo", repo, "--port", str(closed_port), "--no-cdp-probe", "--json"],
        capsys,
    )
    assert rc == 0
    data_status = json.loads(out_j)
    assert data_status["schema_version"] == ab.PROBE_SCHEMA_VERSION
    assert data_status["universal_surface_order"] == ["desktop", "browser"]

    # Other 7 subcommands in human + JSON
    cases: list[tuple[list[str], str]] = [
        (["hands", "desktop", "--app", "notepad.exe", "--action", "click", "--dry-run", "--repo", repo], "desktop"),
        (["hands", "act", "--goal", "inspect canvas", "--dry-run", "--repo", repo], "act"),
        (["hands", "windows", "--repo", repo], "windows"),
        (["hands", "capture", "--app", "notepad.exe", "--repo", repo], "capture"),
        (
            ["hands", "browse", "--urls", "https://docs.python.org/3/", "--dry-run", "--repo", repo],
            "browse",
        ),
        (["hands", "attach", "--port", str(closed_port), "--host", "127.0.0.1", "--repo", repo], "attach"),
        (["hands", "policy", "--action", "click", "--target", "notepad.exe", "--repo", repo], "policy"),
    ]
    for argv, label in cases:
        rc_h, out_h, _ = _invoke_cli(entry, argv, capsys)
        assert rc_h == 0, f"{entry_name} {label} human exited {rc_h}: {out_h}"
        assert out_h.strip()

        rc_j, out_j, _ = _invoke_cli(entry, [*argv, "--json"], capsys)
        assert rc_j == 0, f"{entry_name} {label} json exited {rc_j}: {out_j}"
        parsed = json.loads(out_j)
        assert isinstance(parsed, dict)


@pytest.mark.parametrize("entry_name", ["pkg_cli", "script_cli"])
def test_hands_cli_exit_code_contract(
    entry_name: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = _load_cli_entrypoints()[entry_name]
    repo = str(tmp_path)
    closed_port = _get_closed_loopback_port()

    # Exit 0 cases
    zero_cases = [
        ["hands", "status", "--repo", repo, "--no-cdp-probe", "--json"],
        ["hands", "policy", "--action", "click", "--target", "notepad.exe", "--repo", repo, "--json"],
        ["hands", "policy", "--action", "checkout", "--target", "https://shop.example.com", "--repo", repo, "--json"],
        ["hands", "attach", "--port", str(closed_port), "--repo", repo, "--json"],
        ["hands", "windows", "--repo", repo, "--json"],
        ["hands", "capture", "--app", "notepad.exe", "--repo", repo, "--json"],
        ["hands", "desktop", "--app", "notepad.exe", "--action", "click", "--dry-run", "--repo", repo, "--json"],
        ["hands", "act", "--goal", "inspect canvas", "--dry-run", "--repo", repo, "--json"],
        ["hands", "browse", "--urls", "https://docs.python.org/3/", "--dry-run", "--repo", repo, "--json"],
    ]
    for argv in zero_cases:
        rc, out, _ = _invoke_cli(entry, argv, capsys)
        assert rc == 0, f"{entry_name} {argv} expected exit 0, got {rc}: {out}"

    # Exit 2 cases: Tier-B human-handoff pauses
    tier_b_cases = [
        ["hands", "desktop", "--app", "wallet", "--action", "checkout", "--repo", repo, "--json"],
        [
            "hands",
            "desktop",
            "--app",
            "notepad.exe",
            "--tier",
            "foreground_copilot",
            "--action",
            "click",
            "--repo",
            repo,
            "--json",
        ],
        [
            "hands",
            "act",
            "--goal",
            "checkout payment https://shop.example.com",
            "--repo",
            repo,
            "--json",
        ],
        [
            "hands",
            "browse",
            "--urls",
            "https://shop.example.com/checkout",
            "--repo",
            repo,
            "--json",
        ],
    ]
    for argv in tier_b_cases:
        rc, out, _ = _invoke_cli(entry, argv, capsys)
        assert rc == 2, f"{entry_name} {argv} expected exit 2, got {rc}: {out}"
        parsed = json.loads(out)
        assert parsed.get("ok") is False

    # Exit 2 cases: Kill-switch engaged
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "cul_kill_switch").write_text("stop\n", encoding="utf-8")

    # policy still exits 0 even under kill-switch
    rc_pol, out_pol, _ = _invoke_cli(
        entry,
        ["hands", "policy", "--action", "click", "--target", "notepad.exe", "--repo", repo, "--json"],
        capsys,
    )
    assert rc_pol == 0
    assert json.loads(out_pol)["tier"] == "BLOCKED"

    for argv in (
        ["hands", "desktop", "--app", "notepad.exe", "--action", "click", "--repo", repo, "--json"],
        ["hands", "act", "--goal", "inspect canvas", "--repo", repo, "--json"],
        ["hands", "browse", "--urls", "https://docs.python.org/3/", "--repo", repo, "--json"],
        ["hands", "windows", "--repo", repo, "--json"],
        ["hands", "capture", "--app", "notepad.exe", "--repo", repo, "--json"],
    ):
        rc, out, _ = _invoke_cli(entry, argv, capsys)
        assert rc == 2, f"{entry_name} kill-switch {argv} expected exit 2, got {rc}: {out}"
        assert json.loads(out).get("kill_switch_engaged") is True


def test_fractalpus_cli_hands_status_fast_path_isolation(tmp_path: Path) -> None:
    # 1. Verify CLI subprocess works cleanly
    proc_cli = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "hands",
            "status",
            "--no-cdp-probe",
            "--json",
            "--repo",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=15,
        check=False,
    )
    assert proc_cli.returncode == 0, proc_cli.stderr
    cli_data = json.loads(proc_cli.stdout)
    assert cli_data["schema_version"] == ab.PROBE_SCHEMA_VERSION

    # 2. Verify no eager import of argparse, fractalpus.cul, or _cli_mod_cache
    probe_code = (
        "import io, json, sys, contextlib\n"
        "from fractalpus import cli\n"
        "buf = io.StringIO()\n"
        "with contextlib.redirect_stdout(buf):\n"
        f"    rc = cli.main(['hands', 'status', '--no-cdp-probe', '--json', '--repo', {str(tmp_path)!r}])\n"
        "report = {\n"
        "    'rc': rc,\n"
        "    'has_argparse': 'argparse' in sys.modules,\n"
        "    'has_cul_pkg': 'fractalpus.cul' in sys.modules,\n"
        "    'cli_mod_cached': cli._cli_mod_cache is not None,\n"
        "    'payload': json.loads(buf.getvalue()),\n"
        "}\n"
        "print(json.dumps(report))\n"
    )
    proc_iso = subprocess.run(
        [sys.executable, "-B", "-c", probe_code],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=15,
        check=False,
    )
    assert proc_iso.returncode == 0, proc_iso.stderr
    report = json.loads(proc_iso.stdout)
    assert report["rc"] == 0
    assert report["has_argparse"] is False
    assert report["has_cul_pkg"] is False
    assert report["cli_mod_cached"] is False
    assert report["payload"]["schema_version"] == ab.PROBE_SCHEMA_VERSION


def test_public_hygiene_and_doc_sync_parity() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(HYGIENE_SCRIPT)],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr


# ---------------------------------------------------------------------------
# 4. S-01b Containment, P-01 Privacy Redaction, Rev-28 Tabs, Hook Fast-Path
# ---------------------------------------------------------------------------


def test_s01b_foreground_copilot_fail_closed_matrix(tmp_path: Path) -> None:
    cases = [
        # Desktop unarmed foreground_copilot
        dict(action="click", target="notepad.exe", surface="desktop", desktop_tier="foreground_copilot"),
        # Browser unarmed foreground_copilot
        dict(action="click", target="http://127.0.0.1:8000", surface="browser", desktop_tier="foreground_copilot"),
        # Context downgrade attempt cannot bypass foreground_copilot check
        dict(
            action="click",
            target="notepad.exe",
            surface="desktop",
            desktop_tier="foreground_copilot",
            context={"desktop_tier": "isolated_hdesk"},
        ),
        # Explicit arm_foreground_copilot=False overrides context copilot_armed=True
        dict(
            action="click",
            target="notepad.exe",
            surface="desktop",
            desktop_tier="foreground_copilot",
            context={"copilot_armed": True},
            arm_foreground_copilot=False,
        ),
    ]
    for kwargs in cases:
        pol = ab.evaluate_hands_policy(repo_root=tmp_path, **kwargs)
        assert pol["allowed"] is False, (kwargs, pol)
        assert pol["requires_human_handoff"] is True, (kwargs, pol)
        assert pol["rule_id"] == "FOREGROUND_COPILOT_UNARMED", (kwargs, pol)
        assert pol.get("denial_reason") == "foreground_copilot_not_armed", (kwargs, pol)
        assert "foreground_copilot_not_armed" in str(pol.get("reason", "")), (kwargs, pol)


def test_p01_hands_status_and_attach_mask_home_and_redact_ws(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = _load_cli_entrypoints()["script_cli"]
    username = Path.home().name
    has_meaningful_user = len(username) >= 3

    rc, out_status, _ = _invoke_cli(
        entry,
        ["hands", "status", "--repo", str(tmp_path), "--no-cdp-probe", "--json"],
        capsys,
    )
    assert rc == 0
    status_data = json.loads(out_status)
    browser = status_data.get("browser") or {}
    for field in ("persistent_profile_dir", "attach_launch_hint", "binary_path"):
        val = browser.get(field)
        if isinstance(val, str) and has_meaningful_user:
            assert username not in val, f"OS username leaked in browser.{field}: {val!r}"
    desktop = status_data.get("desktop") or {}
    for field in ("cul_cli_path", "culd_path", "binary_path"):
        val = desktop.get(field)
        if isinstance(val, str) and has_meaningful_user:
            assert username not in val, f"OS username leaked in desktop.{field}: {val!r}"

    with _fake_cdp_server(browser_version="Chrome/136.0.1.2", ws_path="/devtools/browser/secret-tok-123") as (port, _, _):
        rc_a, out_attach, _ = _invoke_cli(
            entry,
            ["hands", "attach", "--host", "127.0.0.1", "--port", str(port), "--repo", str(tmp_path), "--json"],
            capsys,
        )
        assert rc_a == 0
        attach_data = json.loads(out_attach)
        assert attach_data["ws_debugger_url"] == f"ws://127.0.0.1:{port}/devtools/browser/<redacted>"
        assert "secret-tok-123" not in out_attach

    assert ab.redact_ws_debugger_url("ws://127.0.0.1:9222/devtools/page/abc-def-999") == (
        "ws://127.0.0.1:9222/devtools/page/<redacted>"
    )
    assert ab.redact_ws_debugger_url("ws://127.0.0.1:9222/devtools/browser/xyz-123") == (
        "ws://127.0.0.1:9222/devtools/browser/<redacted>"
    )


def test_rev28_cli_max_tabs_unbounded_and_rejects_non_positive(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = _load_cli_entrypoints()["script_cli"]
    repo = str(tmp_path)

    for good_tabs in (None, 64, 128, 256):
        argv = ["hands", "browse", "--urls", "https://docs.python.org/3/", "--dry-run", "--repo", repo, "--json"]
        if good_tabs is not None:
            argv.extend(["--max-tabs", str(good_tabs)])
        rc, out, _ = _invoke_cli(entry, argv, capsys)
        assert rc == 0, f"max_tabs={good_tabs} failed: {out}"
        parsed = json.loads(out)
        assert parsed["max_tabs"] == good_tabs, (good_tabs, parsed)

    for bad_tabs in ("0", "-1"):
        rc, _, err = _invoke_cli(
            entry,
            ["hands", "browse", "--urls", "https://docs.python.org/3/", "--max-tabs", bad_tabs, "--dry-run", "--repo", repo],
            capsys,
        )
        assert rc != 0, f"expected non-zero exit for --max-tabs {bad_tabs}"
        assert "positive" in err.lower() or "invalid" in err.lower()


def test_hook_fast_path_stdlib_only_imports() -> None:
    import ast

    stdlib_names = set(getattr(sys, "stdlib_module_names", ()))
    for hook_name in ("session_start.py", "pcp_recovery_hook.py"):
        hook_path = HOOKS_DIR / hook_name
        tree = ast.parse(hook_path.read_text(encoding="utf-8"), filename=str(hook_path))
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root in stdlib_names, f"{hook_name} has non-stdlib top-level import: {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                root = node.module.split(".")[0]
                assert root in stdlib_names, f"{hook_name} has non-stdlib top-level from-import: {node.module}"
