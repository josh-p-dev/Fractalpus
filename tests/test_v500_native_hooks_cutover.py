"""v5.0.0 Native Blood hooks.json cutover, 3-Layer Anti-Brick Shield & S0 composting tests."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.hook_isolation_canary import audit_hooks_pure_stdlib
from hooks import (
    native_cutover,
    post_tool_use_dispatcher,
    pre_invocation_dispatcher,
    pre_tool_use_dispatcher,
)

HOOKS_JSON_PATH = REPO_ROOT / "hooks.json"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _stage_fake_native(
    target_dir: Path,
    py_body: str,
    *,
    stem: str = "fractalpus-native",
    write_sums: bool = True,
) -> tuple[Path, str]:
    target_dir.mkdir(parents=True, exist_ok=True)
    impl_py = target_dir / f"_{stem}_impl.py"
    impl_py.write_text(py_body, encoding="utf-8", newline="\n")
    if os.name == "nt":
        exe = target_dir / f"{stem}.cmd"
        exe.write_text(f'@echo off\r\n"{sys.executable}" -B -I "{impl_py}" %*\r\n', encoding="utf-8")
    else:
        exe = target_dir / stem
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B -I "{impl_py}" "$@"\n', encoding="utf-8", newline="\n")
        exe.chmod(0o755)
    sha = _sha256_file(exe)
    if write_sums:
        (target_dir / "SHA256SUMS.txt").write_text(f"{sha}  {exe.name}\n", encoding="utf-8", newline="\n")
    return exe, sha


def test_hooks_json_structure_and_all_five_phases() -> None:
    data = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    expected = {
        "fractalpus-session-mission": ("SessionStart", "session-start"),
        "fractalpus-pre-invocation": ("PreInvocation", "pre-invocation"),
        "fractalpus-pre-tool-use": ("PreToolUse", "pre-tool-use"),
        "fractalpus-post-tool-use": ("PostToolUse", "post-tool-use"),
        "fractalpus-session-end-octopus": ("Stop", "stop"),
    }
    for section_name, (event_key, phase) in expected.items():
        assert section_name in data, f"Missing section {section_name}"
        sec = data[section_name]
        assert sec.get("enabled") is True
        assert sec.get("nativeCutover") == "auto"
        assert sec.get("nativePhase") == phase
        assert isinstance(sec.get(event_key), list) and len(sec[event_key]) >= 1


def test_three_layer_anti_brick_shield(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.delenv("FRACTALPUS_NATIVE_HOOK_SHA256", raising=False)

    payload = {
        "cwd": str(tmp_path),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
    }

    # 1. Verified native hit -> certified_s0=True
    ok_bin, ok_sha = _stage_fake_native(
        tmp_path / "ok_bin",
        "import json, sys\nprint(json.dumps({'decision': 'allow', 'reason': 'native-certified', 'argv': sys.argv[1:]}))\n",
    )
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(ok_bin))
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_SHA256", ok_sha)

    hit = native_cutover.try_native_hook_phase("pre-tool-use", payload)
    assert hit.ok is True
    assert hit.certified_s0 is True
    assert hit.response is not None and hit.response.get("reason") == "native-certified"
    assert hit.response.get("argv") == ["hooks", "pre-tool-use"]

    # 2. Opt-out env var -> returns unavailable, Layer 3 falls back to Python
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    opted_out = native_cutover.try_native_hook_phase("pre-tool-use", payload)
    assert opted_out.ok is False and opted_out.certified_s0 is False
    fb_opt = native_cutover.run_phase_with_fallback("pre-tool-use", payload)
    assert fb_opt.get("decision") == "allow"
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)

    # 3. Missing binary -> Layer 3 falls back cleanly without bricking
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(tmp_path / "does_not_exist.exe"))
    missing = native_cutover.try_native_hook_phase("pre-tool-use", payload)
    assert missing.ok is False and missing.certified_s0 is False
    assert native_cutover.run_phase_with_fallback("pre-tool-use", payload).get("decision") == "allow"

    # 4. SHA-256 mismatch -> rejected, Layer 3 falls back cleanly
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(ok_bin))
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_SHA256", "0" * 64)
    tampered = native_cutover.try_native_hook_phase("pre-tool-use", payload)
    assert tampered.ok is False and tampered.certified_s0 is False
    assert native_cutover.run_phase_with_fallback("pre-tool-use", payload).get("decision") == "allow"

    # 5. Non-zero exit -> Layer 3 falls back cleanly
    nz_bin, nz_sha = _stage_fake_native(tmp_path / "nz_bin", "import sys; sys.exit(2)\n")
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(nz_bin))
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_SHA256", nz_sha)
    nz = native_cutover.try_native_hook_phase("pre-tool-use", payload)
    assert nz.ok is False and nz.reason.startswith("native_nonzero_exit:")
    assert native_cutover.run_phase_with_fallback("pre-tool-use", payload).get("decision") == "allow"

    # 6. Malformed JSON stdout -> Layer 3 falls back cleanly
    bad_bin, bad_sha = _stage_fake_native(tmp_path / "bad_bin", "print('not-json')\n")
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(bad_bin))
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_SHA256", bad_sha)
    bad = native_cutover.try_native_hook_phase("pre-tool-use", payload)
    assert bad.ok is False and bad.reason == "native_invalid_json"
    assert native_cutover.run_phase_with_fallback("pre-tool-use", payload).get("decision") == "allow"

    # 7. Timeout -> Layer 3 falls back cleanly
    slow_bin, slow_sha = _stage_fake_native(tmp_path / "slow_bin", "import time; time.sleep(2.0)\n")
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(slow_bin))
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_SHA256", slow_sha)
    slow = native_cutover.try_native_hook_phase("pre-tool-use", payload, timeout_s=0.1)
    assert slow.ok is False and slow.reason == "native_timeout"
    assert native_cutover.run_phase_with_fallback("pre-tool-use", payload, timeout_s=0.1).get("decision") == "allow"


def test_s0_rescan_composting_across_all_three_dispatchers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.delenv("FRACTALPUS_DOUBLE_CHECK_S0", raising=False)

    # --- 1. pre_tool_use_dispatcher ---
    ok_bin, ok_sha = _stage_fake_native(
        tmp_path / "s0_bin",
        "import json\nprint(json.dumps({'decision': 'allow', 'additionalContext': '[NATIVE-S0-OK]'}))\n",
    )
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(ok_bin))
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_SHA256", ok_sha)

    calls = {"safety": 0, "stale": 0}
    monkeypatch.setattr(
        pre_tool_use_dispatcher,
        "_run_universal_safety_guard",
        lambda *_a, **_kw: calls.__setitem__("safety", calls["safety"] + 1) or None,
    )
    monkeypatch.setattr(
        pre_tool_use_dispatcher,
        "_run_shift_staleness_pre_tool_use",
        lambda *_a, **_kw: calls.__setitem__("stale", calls["stale"] + 1) or None,
    )

    pre_payload = {
        "cwd": str(tmp_path),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
    }
    res_native = pre_tool_use_dispatcher.dispatch_pre_tool_use(pre_payload)
    assert res_native.get("decision") == "allow"
    assert calls["safety"] == 0 and calls["stale"] == 0

    # With FRACTALPUS_DOUBLE_CHECK_S0=1, Python S0 guards MUST run
    monkeypatch.setenv("FRACTALPUS_DOUBLE_CHECK_S0", "1")
    pre_tool_use_dispatcher.dispatch_pre_tool_use(pre_payload)
    assert calls["safety"] == 1 and calls["stale"] == 1
    monkeypatch.delenv("FRACTALPUS_DOUBLE_CHECK_S0", raising=False)

    # When native is disabled, Python S0 guards MUST run
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    pre_tool_use_dispatcher.dispatch_pre_tool_use(pre_payload)
    assert calls["safety"] == 2 and calls["stale"] == 2
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)

    # Uncertified/monkeypatched try_native_pre_tool_use_handoff MUST still run defense-in-depth
    monkeypatch.setattr(
        pre_tool_use_dispatcher,
        "try_native_pre_tool_use_handoff",
        lambda *_a, **_kw: {"decision": "allow"},
    )
    pre_tool_use_dispatcher.dispatch_pre_tool_use(pre_payload)
    assert calls["safety"] == 3 and calls["stale"] == 3

    # --- 2. pre_invocation_dispatcher ---
    # pcp_recovery_hook MUST still run; shift_staleness_guard & fractal_topology_guard skipped when certified_s0
    pre_inv_calls = {"pcp": 0, "stale": 0, "topo": 0}
    pcp_mod = pre_invocation_dispatcher._load_sibling_module("pcp_recovery_hook")
    stale_mod = pre_invocation_dispatcher._load_sibling_module("shift_staleness_guard")
    topo_mod = pre_invocation_dispatcher._load_sibling_module("fractal_topology_guard")
    monkeypatch.setattr(
        pcp_mod,
        "handle_pre_invocation",
        lambda _p: pre_inv_calls.__setitem__("pcp", pre_inv_calls["pcp"] + 1) or {"systemMessage": "PCP_KEPT"},
    )
    monkeypatch.setattr(
        stale_mod,
        "handle_pre_invocation",
        lambda _p: pre_inv_calls.__setitem__("stale", pre_inv_calls["stale"] + 1) or {},
    )
    monkeypatch.setattr(
        topo_mod,
        "handle_payload",
        lambda _p: pre_inv_calls.__setitem__("topo", pre_inv_calls["topo"] + 1) or {},
    )
    inv_payload = {"cwd": str(tmp_path), "conversationId": "conv-s0-compost"}
    inv_res = pre_invocation_dispatcher.dispatch_pre_invocation(inv_payload)
    assert "[NATIVE-S0-OK]" in inv_res.get("additionalContext", "")
    assert "PCP_KEPT" in inv_res.get("systemMessage", "")
    assert pre_inv_calls["pcp"] == 1
    assert pre_inv_calls["stale"] == 0 and pre_inv_calls["topo"] == 0

    monkeypatch.setenv("FRACTALPUS_DOUBLE_CHECK_S0", "1")
    pre_invocation_dispatcher.dispatch_pre_invocation(inv_payload)
    assert pre_inv_calls["pcp"] == 2
    assert pre_inv_calls["stale"] == 1 and pre_inv_calls["topo"] == 1
    monkeypatch.delenv("FRACTALPUS_DOUBLE_CHECK_S0", raising=False)

    # --- 3. post_tool_use_dispatcher ---
    # Python post_tool_use still runs for reread/spool telemetry; stop_push_hook skipped when native handled DONE
    post_calls = {"ptu": 0, "stop_push": 0}
    ptu_mod = post_tool_use_dispatcher._load_sibling_module("post_tool_use")
    monkeypatch.setattr(
        ptu_mod,
        "handle_post_tool_use",
        lambda _p: post_calls.__setitem__("ptu", post_calls["ptu"] + 1) or False,
    )

    class _FakeStopPush:
        @staticmethod
        def handle_post_tool_or_stop(_p: dict[str, Any]) -> dict[str, Any]:
            post_calls["stop_push"] += 1
            return {"triggered": True}

    orig_load = post_tool_use_dispatcher._load_sibling_module

    def _patched_load(name: str) -> Any:
        if name in ("_stop_push_hook", "stop_push_hook"):
            return _FakeStopPush
        return orig_load(name)

    monkeypatch.setattr(post_tool_use_dispatcher, "_load_sibling_module", _patched_load)
    post_payload = {
        "cwd": str(tmp_path),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
        "toolResult": {"exitCode": 0, "output": "clean"},
    }
    post_res = post_tool_use_dispatcher.dispatch_post_tool_use(post_payload)
    assert "[NATIVE-S0-OK]" in post_res.get("additionalContext", "")
    assert post_calls["ptu"] == 1
    assert post_calls["stop_push"] == 0

    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    post_tool_use_dispatcher.dispatch_post_tool_use(post_payload)
    assert post_calls["stop_push"] == 1
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)


def test_build_direct_native_hooks_json_all_five_phases() -> None:
    unified = native_cutover.build_direct_native_hooks_json("/opt/bin/fractalpus-native")
    assert unified["fractalpus-session-mission"]["SessionStart"][0]["command"] == "/opt/bin/fractalpus-native hooks session-start"
    assert unified["fractalpus-pre-invocation"]["PreInvocation"][0]["command"] == "/opt/bin/fractalpus-native hooks pre-invocation"
    assert unified["fractalpus-pre-tool-use"]["PreToolUse"][0]["hooks"][0]["command"] == "/opt/bin/fractalpus-native hooks pre-tool-use"
    assert unified["fractalpus-post-tool-use"]["PostToolUse"][0]["hooks"][0]["command"] == "/opt/bin/fractalpus-native hooks post-tool-use"
    assert unified["fractalpus-session-end-octopus"]["Stop"][0]["command"] == "/opt/bin/fractalpus-native hooks stop"

    standalone = native_cutover.build_direct_native_hooks_json(r"C:\Program Files\Fractalpus\fractalpus-hooks.exe")
    assert standalone["fractalpus-pre-tool-use"]["PreToolUse"][0]["hooks"][0]["command"] == (
        r'"C:\Program Files\Fractalpus\fractalpus-hooks.exe" pre-tool-use'
    )


def test_session_start_and_stop_fallbacks_delegate_to_real_handlers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    ss_mod = native_cutover._load_sibling_module("session_start")
    stop_mod = native_cutover._load_sibling_module("session_end_octopus_hook")

    monkeypatch.setattr(
        ss_mod,
        "build_session_injection",
        lambda p: {"additionalContext": f"SESSION_START_OK:{p.get('conversationId')}"},
    )
    monkeypatch.setattr(
        stop_mod,
        "run_stop_hook",
        lambda p: {"systemMessage": f"STOP_OK:{p.get('conversationId')}"},
    )

    ss_res = native_cutover.run_phase_with_fallback("session-start", {"conversationId": "c1", "cwd": str(tmp_path)})
    assert ss_res == {"additionalContext": "SESSION_START_OK:c1"}

    stop_res = native_cutover.run_phase_with_fallback("stop", {"conversationId": "c2", "cwd": str(tmp_path)})
    assert stop_res == {"systemMessage": "STOP_OK:c2"}


def test_build_direct_native_hooks_json_preserves_custom_user_callbacks(tmp_path: Path) -> None:
    custom_template = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    custom_template["fractalpus-pre-invocation"]["PreInvocation"].append(
        {"type": "command", "command": "echo custom-user-callback", "timeout": 5}
    )
    custom_template["fractalpus-pre-tool-use"]["PreToolUse"][0]["hooks"].append(
        {"type": "command", "command": "/usr/local/bin/my-audit-tool --check", "timeout": 5}
    )
    tpl_path = tmp_path / "hooks.json"
    tpl_path.write_text(json.dumps(custom_template, indent=2), encoding="utf-8")

    rewritten = native_cutover.build_direct_native_hooks_json("/opt/bin/fractalpus-native", template_path=tpl_path)
    pre_inv_cmds = [x["command"] for x in rewritten["fractalpus-pre-invocation"]["PreInvocation"]]
    assert pre_inv_cmds == ["/opt/bin/fractalpus-native hooks pre-invocation", "echo custom-user-callback"]
    pre_tool_cmds = [x["command"] for x in rewritten["fractalpus-pre-tool-use"]["PreToolUse"][0]["hooks"]]
    assert pre_tool_cmds == ["/opt/bin/fractalpus-native hooks pre-tool-use", "/usr/local/bin/my-audit-tool --check"]


def test_audit_hooks_pure_stdlib_zero_violations() -> None:
    assert audit_hooks_pure_stdlib(REPO_ROOT / "hooks") == []
