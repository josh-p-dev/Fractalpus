"""Behavioral contract tests for fractalpus.ghost_hands.autonomic_bootstrap."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import pytest

MODULE_PATH = (
    Path(__file__).resolve().parent.parent
    / "fractalpus"
    / "ghost_hands"
    / "autonomic_bootstrap.py"
)

REQUIRED_PUBLIC_SYMBOLS = (
    "normalize_desktop_tier",
    "normalize_browser_mode",
    "mask_home_path",
    "redact_ws_debugger_url",
    "generate_cdp_launch_shortcut",
    "probe_ghost_hands_readiness",
    "format_ghost_hands_hint",
    "evaluate_hands_policy",
    "discover_desktop_windows",
    "capture_desktop_surface",
    "dispatch_hands_desktop",
    "dispatch_hands_browse",
    "dispatch_hands_act",
    "dispatch_hands_attach",
)


def _load_standalone():
    spec = importlib.util.spec_from_file_location("_gh4_autonomic_bootstrap", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_gh4_autonomic_bootstrap"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_standalone_load_and_public_symbols():
    mod = _load_standalone()
    for name in REQUIRED_PUBLIC_SYMBOLS:
        assert hasattr(mod, name), f"Missing required public symbol: {name}"
        assert callable(getattr(mod, name)), f"Symbol not callable: {name}"


def test_normalize_browser_mode_defaults_to_auto_dual():
    mod = _load_standalone()
    assert mod.normalize_browser_mode(None) == "auto_dual"
    assert mod.normalize_browser_mode("") == "auto_dual"
    assert mod.normalize_browser_mode("auto") == "auto_dual"
    assert mod.normalize_browser_mode("auto_dual") == "auto_dual"
    assert mod.normalize_browser_mode("persistent") == "persistent_profile"
    assert mod.normalize_browser_mode("attach") == "attach_user"


def test_normalize_desktop_tier_aliases():
    mod = _load_standalone()
    assert mod.normalize_desktop_tier(None) == "isolated_hdesk"
    assert mod.normalize_desktop_tier("watchable_vd") == "watchable_os_desktop"
    assert mod.normalize_desktop_tier("foreground_copilot") == "foreground_copilot"


def test_redact_ws_debugger_url_and_mask_home_path():
    mod = _load_standalone()
    raw_ws = "ws://127.0.0.1:9222/devtools/browser/abc123-def456-7890"
    redacted = mod.redact_ws_debugger_url(raw_ws)
    assert redacted is not None
    assert "abc123-def456-7890" not in redacted
    assert "127.0.0.1:9222" in redacted

    assert mod.mask_home_path(r"C:\Us" + r"ers\alice\Documents\secret.txt") == r"%USERPROFILE%\Documents\secret.txt"
    assert mod.mask_home_path("/Us" + "ers/alice/Documents/secret.txt") == "~/Documents/secret.txt"
    assert mod.mask_home_path("/ho" + "me/alice/Documents/secret.txt") == "~/Documents/secret.txt"


def test_kill_switch_fail_closed(tmp_path: Path):
    mod = _load_standalone()
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "ghost_hands_kill_switch").write_text("paused\n", encoding="utf-8")

    hint = mod.format_ghost_hands_hint(tmp_path, use_cache=False)
    assert "PAUSED" in hint or "kill-switch" in hint.lower()

    pol = mod.evaluate_hands_policy("click", "notepad", repo_root=tmp_path)
    assert pol["allowed"] is False
    assert pol["kill_switch_engaged"] is True
    assert pol["tier"] == "BLOCKED"

    res = mod.dispatch_hands_desktop(app="notepad", actions=["click"], repo_root=tmp_path)
    assert res["ok"] is False
    assert res["kill_switch_engaged"] is True


@pytest.mark.parametrize(
    ("action", "target", "expected_wall"),
    [
        ("solve_captcha", "https://example.com", "captcha_or_turnstile"),
        ("login", "https://example.com", "missing_login_or_mfa"),
        ("kyc_identity_verification", "https://example.com", "kyc_identity_verification"),
        ("checkout", "https://example.com/pay", "outbound_financial_spend"),
        ("read_private_key", "keystore.pem", "secret_keystore_or_private_key_access"),
    ],
)
def test_immutable_hard_walls_fail_closed(tmp_path: Path, action: str, target: str, expected_wall: str):
    mod = _load_standalone()
    pol = mod.evaluate_hands_policy(action, target, repo_root=tmp_path)
    assert pol["allowed"] is False
    assert pol["requires_human_handoff"] is True
    assert pol["rule_id"] == expected_wall


def test_ssrf_blocked_fail_closed(tmp_path: Path):
    mod = _load_standalone()
    pol = mod.evaluate_hands_policy("browse", "http://169.254.169.254/latest/meta-data/", repo_root=tmp_path)
    assert pol["allowed"] is False
    assert pol["rule_id"] == "BLOCKED_SSRF"


def test_private_capture_path_rejected_inside_git_repo(tmp_path: Path):
    mod = _load_standalone()
    bad_path = tmp_path / "screenshot.png"
    res = mod.capture_desktop_surface(
        repo_root=tmp_path,
        app="notepad",
        out_path=str(bad_path),
    )
    assert res["ok"] is False
    assert res["captured"] is False
    assert res["backend"] == "privacy_rail"


def test_no_invented_caps_or_static_html_fallbacks():
    mod = _load_standalone()
    val, err = mod._validate_max_tabs(500)
    assert err is None
    assert val == 500
    val_none, err_none = mod._validate_max_tabs(None)
    assert err_none is None
    assert val_none is None

    source = MODULE_PATH.read_text(encoding="utf-8")
    assert "static_html" not in source
    assert "HARD_CAP_" not in source
