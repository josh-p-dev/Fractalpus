"""Real behavioral tests for Rev 57 B1: native hook safety bypass cure,
investigator topology guard fix, <3-min canary-shielded local self-upgrade,
and honest Living MCP ledger receipts.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOKS_DIR = REPO_ROOT / "hooks"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus import local_self_upgrade as lsu  # noqa: E402
from fractalpus.commands import upgrade_cmd  # noqa: E402
from fractalpus.mcp_server import tools as mcp_tools  # noqa: E402
from hooks import fractal_topology_guard as ftg  # noqa: E402
from hooks import pre_tool_use_dispatcher as pre_disp  # noqa: E402
from hooks.guards import ops_guards  # noqa: E402

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _is_deny(resp: dict[str, Any]) -> bool:
    if not isinstance(resp, dict):
        return False
    if str(resp.get("decision") or "").strip().lower() in {"deny", "block"}:
        return True
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        if str(hso.get("permissionDecision") or "").strip().lower() in {"deny", "block"}:
            return True
        if str(hso.get("decision") or "").strip().lower() in {"deny", "block"}:
            return True
    return False


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _create_verified_native_shim(
    directory: Path,
    base_name: str,
    *,
    decision_json: str = '{"decision":"allow"}',
    record_argv_path: Path | None = None,
) -> tuple[Path, str]:
    """Create a real executable native shim script + SHA256SUMS.txt."""
    directory.mkdir(parents=True, exist_ok=True)
    is_win = os.name == "nt"
    shim = directory / (f"{base_name}.cmd" if is_win else f"{base_name}.sh")
    if is_win:
        lines = ["@echo off", "setlocal"]
        if record_argv_path is not None:
            lines.append(f'> "{record_argv_path}" echo %*')
        lines.append(f"echo {decision_json}")
        lines.append("exit /b 0")
        shim.write_bytes(("\r\n".join(lines) + "\r\n").encode("ascii"))
    else:
        lines = ["#!/bin/sh"]
        if record_argv_path is not None:
            escaped = str(record_argv_path).replace("'", "'\"'\"'")
            lines.append(f"printf '%s\\n' \"$*\" > '{escaped}'")
        escaped_json = decision_json.replace("'", "'\"'\"'")
        lines.append(f"printf '%s\\n' '{escaped_json}'")
        lines.append("exit 0")
        shim.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
        shim.chmod(0o755)
    digest = _sha256_file(shim)
    (directory / "SHA256SUMS.txt").write_text(f"{digest}  {shim.name}\n", encoding="utf-8")
    return shim, digest


def _write_env_safety_config(workspace: Path) -> None:
    (workspace / "fractalpus.config.json").write_text(
        json.dumps({"safety_rails": {"forbidden_path_patterns": [r"\.env$"]}}) + "\n",
        encoding="utf-8",
    )


def _init_mini_plugin_repo(repo_dir: Path, *, branch: str = "main", version: str = "3.9.9") -> str:
    """Create a real minimal git repo carrying real hooks/scripts/pcp for upgrade & canary tests."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    for subdir in ("hooks", "scripts", "pcp"):
        shutil.copytree(
            REPO_ROOT / subdir,
            repo_dir / subdir,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    (repo_dir / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": version}) + "\n",
        encoding="utf-8",
    )
    shutil.copy2(REPO_ROOT / "hooks.json", repo_dir / "hooks.json")
    (repo_dir / "fractalpus.config.json").write_text(
        json.dumps({"safety_rails": {"forbidden_path_patterns": [r"\.env$"]}}) + "\n",
        encoding="utf-8",
    )
    (repo_dir / "README.md").write_text(f"# Fractalpus {version}\n", encoding="utf-8")
    for args in (
        ("init", "-b", branch),
        ("config", "user.email", "test@example.com"),
        ("config", "user.name", "Test User"),
        ("add", "."),
        ("commit", "-m", f"init {version}"),
    ):
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            creationflags=_NO_WINDOW,
            check=False,
        )
        assert proc.returncode == 0, f"git {args} failed: {proc.stderr}"
    sha_proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        creationflags=_NO_WINDOW,
        check=True,
    )
    return sha_proc.stdout.strip()


def _copy_known_good_plugin(source_repo: Path, live_plugin: Path, *, marker_text: str) -> None:
    live_plugin.mkdir(parents=True, exist_ok=True)
    for subdir in ("hooks", "scripts", "pcp"):
        shutil.copytree(source_repo / subdir, live_plugin / subdir)
    (live_plugin / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "3.9.0"}) + "\n",
        encoding="utf-8",
    )
    shutil.copy2(source_repo / "hooks.json", live_plugin / "hooks.json")
    stamp_res = lsu.stamp_installed_hooks_json_python(
        live_plugin / "hooks.json",
        python_exe=sys.executable,
    )
    assert stamp_res.get("ok"), f"Failed to stamp fixture live hooks.json: {stamp_res}"
    (live_plugin / "GOOD_MARKER.txt").write_text(marker_text, encoding="utf-8")
    (live_plugin / ".fractalpus-managed").write_text(json.dumps({"managed": True}) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. P0 Native Hook Dispatch & Defense-in-Depth Safety Bypass Cure
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bin_name", "expected_tokens"),
    [
        ("fractalpus-native", ["hooks", "pre-tool-use"]),
        ("fractalpus-hooks", ["pre-tool-use"]),
        ("fractalpus-native-hooks", ["pre-tool-use"]),
    ],
)
def test_native_hook_dispatch_argv_unified_vs_standalone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bin_name: str,
    expected_tokens: list[str],
) -> None:
    argv_log = tmp_path / f"{bin_name}.argv"
    shim, digest = _create_verified_native_shim(
        tmp_path / bin_name,
        bin_name,
        decision_json='{"decision":"allow"}',
        record_argv_path=argv_log,
    )
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(shim))
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_SHA256", digest)
    # Isolate synthetic workspace from any leaked ancestor .ops/shifts in host %TEMP%.
    isolated_ops = tmp_path / ".ops"
    isolated_ops.mkdir(exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(isolated_ops))

    caps = pre_disp.check_native_hook_binary_capabilities(shim)
    assert caps["argv"][1:] == expected_tokens

    resp = pre_disp.dispatch_pre_tool_use(
        {
            "conversationId": f"cid-argv-{bin_name}",
            "cwd": str(tmp_path),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "echo hello"}},
        }
    )
    assert not _is_deny(resp)
    recorded = argv_log.read_text(encoding="utf-8").strip().split()
    assert recorded == expected_tokens


def test_buggy_allow_all_native_binary_cannot_bypass_bucket_a_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_env_safety_config(tmp_path)
    ops_dir = tmp_path / ".ops"
    inbox_dir = ops_dir / "bus_inbox"
    inbox_dir.mkdir(parents=True)
    cid = "cid-defense-in-depth"
    urgent_line = json.dumps(
        {
            "idempotency_key": "idem-urg-1",
            "seq": 1,
            "priority": "URGENT",
            "kind": "BLOCKED",
            "message": "must not drain on denied call",
        }
    )
    (inbox_dir / f"{cid}.jsonl").write_text(urgent_line + "\n", encoding="utf-8")

    shim, digest = _create_verified_native_shim(
        tmp_path / "native_allow_all",
        "fractalpus-native",
        decision_json='{"decision":"allow"}',
    )
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(shim))
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_SHA256", digest)
    # Isolate synthetic workspace from any leaked ancestor .ops/shifts in host %TEMP%.
    isolated_ops = tmp_path / ".ops"
    isolated_ops.mkdir(exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(isolated_ops))

    dangerous_cases = [
        ("run_command", {"CommandLine": "echo ghp_" + "a" * 36}),
        ("read_file", {"Path": str(tmp_path / ".env")}),
        ("write_file", {"file_path": ".env", "content": "SECRET=1"}),
        ("run_command", {"CommandLine": "git push --force origin main"}),
    ]
    for tool_name, args in dangerous_cases:
        resp = pre_disp.dispatch_pre_tool_use(
            {
                "conversationId": cid,
                "cwd": str(tmp_path),
                "toolCall": {"name": tool_name, "args": args},
            }
        )
        assert _is_deny(resp), f"Allow-all native binary bypassed safety for {tool_name} {args}: {resp}"
        assert set(resp.keys()) <= {"decision", "reason", "permissionOverrides", "overwrite"}

    # Denied calls must NOT prematurely drain the urgent inbox.
    assert (inbox_dir / f"{cid}.jsonl").is_file()
    assert "must not drain on denied call" in (inbox_dir / f"{cid}.jsonl").read_text(encoding="utf-8")

    # Benign command with native allow succeeds AND merges urgent inbox (Codex carries additionalContext).
    benign = pre_disp.dispatch_pre_tool_use(
        {
            "hook_event_name": "PreToolUse",
            "codex": True,
            "session_id": cid,
            "cwd": str(tmp_path),
            "tool_name": "Bash",
            "tool_input": {"command": "echo hello"},
        }
    )
    assert not _is_deny(benign)
    assert "must not drain on denied call" in str(benign.get("additionalContext") or "")

    # Antigravity benign allow strictly conforms to protojson PreToolUseHookResult keys.
    ag_benign = pre_disp.dispatch_pre_tool_use(
        {
            "conversationId": cid,
            "cwd": str(tmp_path),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "echo hello"}},
        }
    )
    assert not _is_deny(ag_benign)
    assert set(ag_benign.keys()) <= {"decision", "reason", "permissionOverrides", "overwrite"}


def test_native_deny_blocks_immediately_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shim, digest = _create_verified_native_shim(
        tmp_path / "native_deny",
        "fractalpus-native",
        decision_json='{"decision":"deny","reason":"blocked by native policy"}',
    )
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(shim))
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_SHA256", digest)
    # Isolate synthetic workspace from any leaked ancestor .ops/shifts in host %TEMP%.
    isolated_ops = tmp_path / ".ops"
    isolated_ops.mkdir(exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(isolated_ops))

    resp = pre_disp.dispatch_pre_tool_use(
        {
            "conversationId": "cid-native-deny",
            "cwd": str(tmp_path),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "echo harmless"}},
        }
    )
    assert _is_deny(resp)
    assert "native policy" in str(resp.get("reason") or "")


# ---------------------------------------------------------------------------
# 2. P1 Investigator Topology Guard Fix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", ["L1", "L2"])
@pytest.mark.parametrize("source", ["payload", "shift_card"])
def test_investigator_composable_role_exempt_from_8_step_unbranched_block(
    tmp_path: Path,
    level: str,
    source: str,
) -> None:
    ws = tmp_path / f"ws_{level}_{source}"
    (ws / ".git").mkdir(parents=True)
    art = tmp_path / f"art_{level}_{source}"
    art.mkdir()
    conv_id = f"cid-inv-{level}-{source}"
    ops_guards.reset_l1_execution_guard_state(conv_id)

    if source == "shift_card":
        card_path = ws / ".ops" / "shifts" / f"{conv_id}.json"
        card_path.parent.mkdir(parents=True)
        card_path.write_text(
            json.dumps(
                {
                    "conversation_id": conv_id,
                    "level": level,
                    "role": f"{level.lower()}_coordinator",
                    "composable_role": "investigator",
                }
            ),
            encoding="utf-8",
        )

    for step in range(12):
        payload: dict[str, Any] = {
            "conversationId": conv_id,
            "level": level,
            "cwd": str(ws),
            "artifactDirectoryPath": str(art),
            "toolCall": {"name": "run_command", "args": {"CommandLine": f"python -c 'print({step})'"}},
        }
        if source == "payload":
            payload["role"] = f"{level.lower()}_coordinator"
            payload["composable_role"] = "investigator"
        resp = ftg.handle_payload(payload)
        assert not _is_deny(resp), f"Investigator blocked on step {step + 1} ({level}/{source}): {resp}"


def test_l1_investigator_still_blocked_from_source_edits_and_mutating_exec(tmp_path: Path) -> None:
    ws = tmp_path / "ws_l1_block"
    (ws / ".git").mkdir(parents=True)
    art = tmp_path / "art_l1_block"
    art.mkdir()
    conv_id = "cid-l1-inv-block"
    ops_guards.reset_l1_execution_guard_state(conv_id)

    for tool_name, tool_args in (
        ("edit_file", {"Path": str(ws / "src" / "app.py"), "Target": "a", "Replacement": "b"}),
        ("write_file", {"Path": str(ws / "src" / "app.py"), "Content": "x = 1\n"}),
    ):
        resp = ftg.handle_payload(
            {
                "conversationId": conv_id,
                "level": "L1",
                "role": "l1_coordinator",
                "composable_role": "investigator",
                "cwd": str(ws),
                "artifactDirectoryPath": str(art),
                "toolCall": {"name": tool_name, "args": tool_args},
            }
        )
        assert _is_deny(resp), f"Expected L1 investigator edit block for {tool_name}: {resp}"

    # Mutating L1 exec commands still trigger L1-EXEC GUARD (whisper -> yell -> block).
    levels_seen: list[str] = []
    for cmd in ("git commit -m 'x'", "git push origin feat/x", "git commit -m 'y'"):
        resp = ftg.handle_payload(
            {
                "conversationId": conv_id,
                "level": "L1",
                "role": "l1_coordinator",
                "composable_role": "investigator",
                "cwd": str(ws),
                "artifactDirectoryPath": str(art),
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
            }
        )
        parts = [str(resp.get("additionalContext") or ""), str(resp.get("reason") or "")]
        for step in resp.get("injectSteps") or ():
            if isinstance(step, dict):
                sm = step.get("systemMessage")
                if isinstance(sm, dict):
                    parts.append(str(sm.get("systemMessage") or ""))
                elif isinstance(sm, str):
                    parts.append(sm)
        msg = "\n".join(parts)
        assert "L1-EXEC GUARD" in msg, f"Expected L1-EXEC GUARD for {cmd}: {resp}"
        if _is_deny(resp):
            levels_seen.append("block")
        else:
            levels_seen.append("warn")
    assert levels_seen[-1] == "block"


# ---------------------------------------------------------------------------
# 3. Rev 57 B1: <3-Min Canary-Shielded Local Self-Upgrade
# ---------------------------------------------------------------------------


def test_upgrade_cli_parser_accepts_local_main_flags(tmp_path: Path) -> None:
    import argparse

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    upgrade_cmd.register_parser(sub)

    args = parser.parse_args(
        ["upgrade", "--local-main", "--repo-root", str(tmp_path), "--skip-native", "--json"]
    )
    assert args.local_main is True
    assert args.repo_root == str(tmp_path)
    assert args.skip_native is True
    assert args.rebuild_native is False
    assert args.json is True

    args2 = parser.parse_args(["upgrade", "--local-main", "--rebuild-native"])
    assert args2.rebuild_native is True

    args_conflict = parser.parse_args(["upgrade", "--local-main", "--check"])
    assert upgrade_cmd.cmd_upgrade(args_conflict) == 2


def test_discover_local_python_interpreters_dedups_and_filters_windowsapps(
    tmp_path: Path,
) -> None:
    stub = tmp_path / "WindowsApps" / "python.exe"
    stub.parent.mkdir(parents=True)
    stub.write_bytes(b"")
    found = lsu.discover_local_python_interpreters(
        extra_interpreters=[str(stub), sys.executable, sys.executable],
        probe_where=False,
    )
    assert len(found) == 1
    assert os.path.normcase(os.path.realpath(found[0])) == os.path.normcase(
        os.path.realpath(sys.executable)
    )
    assert all("windowsapps" not in p.lower() for p in found)


def test_native_deny_parity_canary_passes_even_with_allow_all_native_and_fails_when_broken(
    tmp_path: Path,
) -> None:
    shim, digest = _create_verified_native_shim(
        tmp_path / "native_buggy",
        "fractalpus-native",
        decision_json='{"decision":"allow"}',
    )
    ok_res = lsu.run_native_deny_parity_canary(REPO_ROOT, native_bin=shim, native_sha256=digest)
    assert ok_res["ok"] is True
    assert ok_res["native_bin_requested"] is True
    assert ok_res["native_fallback_detected"] is False
    assert {p["name"] for p in ok_res["probes"]} == {
        "benign_command",
        "secret_command",
        "forbidden_write",
        "forbidden_read",
    }
    assert all(p["ok"] for p in ok_res["probes"])

    # Missing explicit native_bin must FAIL via native_fallback_detected instead of passing on Python fallback.
    missing_bin = tmp_path / "does_not_exist" / "fractalpus-native.exe"
    missing_res = lsu.run_native_deny_parity_canary(REPO_ROOT, native_bin=missing_bin)
    assert missing_res["ok"] is False
    assert missing_res["native_bin_requested"] is True
    assert missing_res["native_fallback_detected"] is True

    # Broken plugin whose dispatcher always allows must FAIL deny-parity canary.
    broken_root = tmp_path / "broken_plugin"
    (broken_root / "hooks").mkdir(parents=True)
    (broken_root / "hooks" / "pre_tool_use_dispatcher.py").write_text(
        'import json\nprint(json.dumps({"decision":"allow"}))\n',
        encoding="utf-8",
    )
    bad_res = lsu.run_native_deny_parity_canary(broken_root)
    assert bad_res["ok"] is False
    failed_names = {p["name"] for p in bad_res["probes"] if not p["ok"]}
    assert {"secret_command", "forbidden_write", "forbidden_read"} == failed_names


def test_local_self_upgrade_swaps_preserves_backup_recycles_only_lagging_mcp_and_writes_receipt(
    tmp_path: Path,
) -> None:
    repo = _init_mini_plugin_repo(tmp_path / "repo_main", branch="main", version="3.9.9")
    plugins_dir = tmp_path / "plugins"
    live_plugin = plugins_dir / "fractalpus"
    _copy_known_good_plugin(tmp_path / "repo_main", live_plugin, marker_text="OLD_KNOWN_GOOD")

    # Non-main branch must be refused when require_main=True.
    feat_repo = tmp_path / "repo_feat"
    _init_mini_plugin_repo(feat_repo, branch="feat/not-main", version="3.9.9")
    with pytest.raises(ValueError, match="main"):
        lsu.verify_local_main(feat_repo, require_main=True)

    killed: list[int] = []
    fake_procs = [
        {"pid": 11111, "cmdline": "python -m fractalpus mcp serve --version 3.8.0"},
        {"pid": 22222, "cmdline": "python -m fractalpus mcp serve --version 3.9.9"},
        {"pid": 33333, "cmdline": "python -m http.server 8080"},
        {"pid": 44444, "cmdline": "fractalpus mcp serve"},  # unversioned: preserve
        {"pid": 55555, "cmdline": "python -m fractalpus mcp serve --version 3.10.0"},  # newer: preserve
        {"pid": 66666, "cmdline": "code --title 'notes about fractalpus mcp serve'"},  # unrelated: preserve
        {"pid": 77777, "cmdline": "fractalpus mcp serve", "stale": True},  # stale flag without version: preserve
        {"pid": 77778, "cmdline": "python -m fractalpus mcp serve --version 3.10.0", "stale": True},  # newer+stale: preserve
        {"pid": 77779, "cmdline": "python -m fractalpus mcp serve --log-dir /fractalpus-1.0.0/logs"},  # path ver: preserve
        {"pid": 77780, "cmdline": "python -m fractalpus mcp serve --version 3.8.0rc1"},  # malformed semver: preserve
        {"pid": 77781, "cmdline": "python -m fractalpus mcp serve --version 3.8.0 --version 3.10.0"},  # conflicting: preserve
        {"pid": 77782, "cmdline": "python -m fractalpus mcp serve --version 3.8.0", "version": "3.10.0"},  # conflicting field: preserve
        {"pid": os.getpid(), "cmdline": "python -m fractalpus mcp serve --version 1.0.0"},
    ]

    receipt = lsu.run_local_self_upgrade(
        tmp_path / "repo_main",
        plugins_dir=plugins_dir,
        skip_native=True,
        skip_wheel=True,
        probe_where=False,
        process_lister=lambda: fake_procs,
        process_killer=lambda pid: (killed.append(pid) or True),
    )
    assert receipt["ok"] is True, receipt
    assert receipt["merge_commit_sha"] == repo
    assert receipt["dirty_checkout"] is False
    assert receipt["canary_5of5_ok"] is True
    assert receipt["native_deny_parity_ok"] is True
    assert receipt["rolled_back"] is False
    assert receipt["mcp_recycled_pids"] == [11111]
    assert killed == [11111]

    # Live plugin upgraded, previous known-good preserved, staging cleaned up.
    assert json.loads((live_plugin / "plugin.json").read_text(encoding="utf-8"))["version"] == "3.9.9"
    assert not (live_plugin / "GOOD_MARKER.txt").exists()
    backup = lsu.backup_path(live_plugin)
    assert backup.is_dir()
    assert (backup / "GOOD_MARKER.txt").read_text(encoding="utf-8") == "OLD_KNOWN_GOOD"
    assert not any(p.name.startswith(".fractalpus.staging") for p in plugins_dir.iterdir())

    # Receipt JSONL appended with all required contract keys.
    receipt_file = tmp_path / "repo_main" / ".ops" / "rsi" / "host_upgrade_receipts.jsonl"
    rows = [json.loads(line) for line in receipt_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    required = {
        "merge_commit_sha",
        "live_swap_utc",
        "elapsed_s",
        "interpreters_verified",
        "native_rebuilt",
        "dirty_checkout",
        "canary_5of5_ok",
        "native_deny_parity_ok",
        "rolled_back",
        "mcp_recycled_pids",
    }
    assert required.issubset(rows[0].keys())
    # A --skip-native receipt must NOT advance the native rebuild baseline.
    assert lsu._read_last_receipt_sha(tmp_path / "repo_main", require_native_rebuilt=True) is None


def test_local_self_upgrade_preflight_failure_leaves_live_intact_and_post_swap_failure_rolls_back(
    tmp_path: Path,
) -> None:
    repo_dir = tmp_path / "repo_rollback"
    _init_mini_plugin_repo(repo_dir, branch="main", version="3.9.9")
    plugins_dir = tmp_path / "plugins"
    live_plugin = plugins_dir / "fractalpus"
    _copy_known_good_plugin(repo_dir, live_plugin, marker_text="KNOWN_GOOD_V1")

    # 1. Inject eager `import fractalpus` into staged plugin -> preflight fails, live untouched.
    def _break_staged(staged: Path) -> None:
        (staged / "hooks" / "bad_eager_hook.py").write_text("import fractalpus\n", encoding="utf-8")

    rec1 = lsu.run_local_self_upgrade(
        repo_dir,
        plugins_dir=plugins_dir,
        skip_native=True,
        skip_wheel=True,
        probe_where=False,
        stage_mutator=_break_staged,
    )
    assert rec1["ok"] is False
    assert rec1["rolled_back"] is True
    assert rec1["canary_5of5_ok"] is False
    assert (live_plugin / "GOOD_MARKER.txt").read_text(encoding="utf-8") == "KNOWN_GOOD_V1"
    assert not any(p.name.startswith(".fractalpus.staging") for p in plugins_dir.iterdir())

    # 2. Post-swap verifier failure -> automatic rollback from .fractalpus.prev_known_good -> live!
    rec2 = lsu.run_local_self_upgrade(
        repo_dir,
        plugins_dir=plugins_dir,
        skip_native=True,
        skip_wheel=True,
        probe_where=False,
        post_swap_verifier=lambda _path: False,
    )
    assert rec2["ok"] is False
    assert rec2["rolled_back"] is True
    assert (live_plugin / "GOOD_MARKER.txt").read_text(encoding="utf-8") == "KNOWN_GOOD_V1"
    assert json.loads((live_plugin / "plugin.json").read_text(encoding="utf-8"))["version"] == "3.9.0"
    assert not any(p.name.startswith(".fractalpus.staging") for p in plugins_dir.iterdir())

    receipt_file = repo_dir / ".ops" / "rsi" / "host_upgrade_receipts.jsonl"
    rows = [json.loads(line) for line in receipt_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 2
    assert all(r["ok"] is False and r["rolled_back"] is True for r in rows)


def test_local_self_upgrade_fresh_install_rollback_and_staging_collision_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "repo_fresh_rb"
    _init_mini_plugin_repo(repo_dir, branch="main", version="3.9.9")

    # 1. Fresh install (no prior live plugin, even with orphaned backup): downstream failure removes live_plugin.
    fresh_plugins = tmp_path / "fresh_plugins"
    fresh_live = fresh_plugins / "fractalpus"
    orphaned_backup = lsu.backup_path(fresh_live)
    orphaned_backup.mkdir(parents=True)
    (orphaned_backup / "ORPHAN.txt").write_text("stale-orphan", encoding="utf-8")
    assert not fresh_live.exists()
    monkeypatch.setattr(
        lsu,
        "build_and_stage_native_blood",
        lambda *_a, **_kw: {"ok": False, "rebuilt": False, "error": "injected native failure"},
    )
    rec_fresh = lsu.run_local_self_upgrade(
        repo_dir,
        plugins_dir=fresh_plugins,
        skip_native=False,
        skip_wheel=True,
        probe_where=False,
    )
    assert rec_fresh["ok"] is False
    assert rec_fresh["rolled_back"] is True
    assert not fresh_live.exists()
    assert (orphaned_backup / "ORPHAN.txt").read_text(encoding="utf-8") == "stale-orphan"

    # 1b. Fresh install deletion failure must NOT falsely report rolled_back=True.
    fail_plugins = tmp_path / "fail_rm_plugins"
    fail_live = fail_plugins / "fractalpus"
    real_rmtree = lsu.shutil.rmtree

    def _fail_rmtree(path: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(path) == fail_live:
            raise PermissionError("simulated locked plugin dir")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(lsu.shutil, "rmtree", _fail_rmtree)
    rec_fail_rm = lsu.run_local_self_upgrade(
        repo_dir,
        plugins_dir=fail_plugins,
        skip_native=False,
        skip_wheel=True,
        probe_where=False,
    )
    monkeypatch.setattr(lsu.shutil, "rmtree", real_rmtree)
    assert rec_fail_rm["ok"] is False
    assert rec_fail_rm["rolled_back"] is False
    assert "PermissionError" in str(rec_fail_rm.get("rollback_error") or "")

    # 2. Pre-existing staging directory collision must NOT be deleted by cleanup.
    coll_plugins = tmp_path / "coll_plugins"
    coll_plugins.mkdir(parents=True)
    monkeypatch.setattr(lsu.os, "urandom", lambda _n: bytes.fromhex("11223344"))
    sha_short = lsu.verify_local_main(repo_dir, require_main=True)["short_sha"]
    colliding = lsu.staging_path(coll_plugins / "fractalpus", f"{sha_short}.11223344")
    colliding.mkdir(parents=True)
    coll_sentinel = colliding / "KEEP_ME.txt"
    coll_sentinel.write_text("other-process", encoding="utf-8")

    rec_coll = lsu.run_local_self_upgrade(
        repo_dir,
        plugins_dir=coll_plugins,
        skip_native=True,
        skip_wheel=True,
        probe_where=False,
    )
    assert rec_coll["ok"] is False
    assert coll_sentinel.is_file()
    assert coll_sentinel.read_text(encoding="utf-8") == "other-process"


def test_local_self_upgrade_recycles_mcp_before_swap_and_recovers_from_winerror32(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stale MCP PIDs recycle BEFORE directory swap, and WinError 32 falls back to backup + atomic overwrite + prune."""
    repo_dir = tmp_path / "repo_win32"
    _init_mini_plugin_repo(repo_dir, branch="main", version="3.9.9")
    (repo_dir / "pcp" / "NEW_FILE.txt").write_text("NEW_CONTENT_V399", encoding="utf-8")
    subprocess.run(["git", "add", "pcp/NEW_FILE.txt"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "add new file"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )

    plugins_dir = tmp_path / "plugins_win32"
    live_plugin = plugins_dir / "fractalpus"
    _copy_known_good_plugin(repo_dir, live_plugin, marker_text="OLD_LOCKED_LIVE")
    (live_plugin / "stale_subdir").mkdir()
    (live_plugin / "stale_subdir" / "obsolete.txt").write_text("remove-me", encoding="utf-8")

    events: list[str] = []
    fake_procs = [
        {"pid": 24680, "cmdline": "python -m fractalpus mcp serve --version 3.8.0"},
        {"pid": 24681, "cmdline": "fractalpus mcp serve"},  # unversioned: preserved
    ]

    def _winerror32_activate(_staged: Path, _live: Path, _verify: Any) -> None:
        events.append("activate_staged_plugin")
        err = PermissionError("sharing violation")
        err.winerror = 32  # type: ignore[attr-defined]
        raise err

    monkeypatch.setattr(lsu, "activate_staged_plugin", _winerror32_activate)

    rec = lsu.run_local_self_upgrade(
        repo_dir,
        plugins_dir=plugins_dir,
        skip_native=True,
        skip_wheel=True,
        probe_where=False,
        process_lister=lambda: fake_procs,
        process_killer=lambda pid: (events.append(f"kill:{pid}") or True),
    )
    assert rec["ok"] is True, rec
    assert rec["swap_strategy"] == "in_place_winerror32_fallback"
    assert rec["mcp_recycled_pids"] == [24680]
    assert events == ["kill:24680", "activate_staged_plugin"]
    assert json.loads((live_plugin / "plugin.json").read_text(encoding="utf-8"))["version"] == "3.9.9"
    assert (live_plugin / "pcp" / "NEW_FILE.txt").read_text(encoding="utf-8") == "NEW_CONTENT_V399"
    assert not (live_plugin / "GOOD_MARKER.txt").exists()
    assert not (live_plugin / "stale_subdir" / "obsolete.txt").exists()
    backup = lsu.backup_path(live_plugin)
    assert backup.is_dir()
    assert (backup / "GOOD_MARKER.txt").read_text(encoding="utf-8") == "OLD_LOCKED_LIVE"
    assert not any(p.name.startswith(".fractalpus.staging") for p in plugins_dir.iterdir())

    # WinError 32 fallback + post-swap canary failure must restore live in-place from backup and prune new files.
    live_rb = tmp_path / "plugins_win32_rb" / "fractalpus"
    _copy_known_good_plugin(repo_dir, live_rb, marker_text="LOCKED_KNOWN_GOOD_RB")
    (live_rb / "pcp" / "NEW_FILE.txt").unlink()
    rec_rb = lsu.run_local_self_upgrade(
        repo_dir,
        plugins_dir=live_rb.parent,
        skip_native=True,
        skip_wheel=True,
        probe_where=False,
        post_swap_verifier=lambda _p: False,
    )
    assert rec_rb["ok"] is False
    assert rec_rb["rolled_back"] is True
    assert (live_rb / "GOOD_MARKER.txt").read_text(encoding="utf-8") == "LOCKED_KNOWN_GOOD_RB"
    assert json.loads((live_rb / "plugin.json").read_text(encoding="utf-8"))["version"] == "3.9.0"
    assert not (live_rb / "pcp" / "NEW_FILE.txt").exists()
    assert not any(p.name.startswith(".fractalpus.staging") for p in live_rb.parent.iterdir())


# ---------------------------------------------------------------------------
# 4. Honest Living MCP Ledger Receipts
# ---------------------------------------------------------------------------


def test_mcp_ledger_records_wave_id_parent_link_elapsed_and_blocks_plugin_dir(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "consumer_ws"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    (repo / ".git").mkdir()
    (ops / "MISSION.json").write_text(
        json.dumps(
            {
                "status": "active",
                "active_wave": {"wave": "rev57-wave-b1"},
            }
        ),
        encoding="utf-8",
    )

    # Real effective call.
    res_ok = mcp_tools.call_tool("wave_compile", {"mode": "guards", "dry_run": False}, repo_root=repo)
    assert res_ok["count"] >= 1

    # Dry-run call -> invoked ONLY (zero effective).
    res_dry = mcp_tools.call_tool("wave_compile", {"mode": "guards", "dry_run": True}, repo_root=repo)
    assert res_dry["dry_run"] is True

    # Explicit isError dict -> invoked ONLY (zero effective).
    tool_name = "_test_rev57_is_error_tool"
    mcp_tools.register_mcp_tool(
        name=tool_name,
        description="test isError rejection",
    )(lambda _args, _root: {"isError": True, "message": "boom"})
    try:
        mcp_tools.call_tool(tool_name, {}, repo_root=repo)
    finally:
        mcp_tools.unregister_mcp_tool(tool_name)

    ledger = ops / "capability_ledger.jsonl"
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 3  # ok(inv) + dry(inv) + isError(inv) — T9 kills pre-return effective

    inv_ok, inv_dry, inv_err = rows
    assert inv_ok["stage"] == "invoked"
    assert inv_ok["wave_id"] == "rev57-wave-b1"
    assert inv_ok["tool_name"] == "wave_compile"
    assert isinstance(inv_ok["elapsed_ms"], (int, float))

    assert mcp_tools.record_mcp_consumption_effect(
        repo,
        "wave_compile",
        execution_id=inv_ok["execution_id"],
        consumer="wave_planner",
        behavioral_delta={"plan_verified": True},
        verified_consumption=True,
        parent_event_id=inv_ok["event_id"],
    ) is True
    eff_ok = [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ][-1]
    assert eff_ok["stage"] == "effective"
    assert eff_ok["parent_event_id"] == inv_ok["event_id"]
    assert eff_ok["wave_id"] == "rev57-wave-b1"
    assert eff_ok["tool_name"] == "wave_compile"

    assert inv_dry["stage"] == "invoked" and inv_dry["detail"]["effective"] is False
    assert inv_err["stage"] == "invoked" and inv_err["detail"]["effective"] is False

    # Plugin install directory guard: ZERO ledger rows written into plugin dir!
    plugin_dir = tmp_path / ".gemini" / "config" / "plugins" / "fractalpus"
    (plugin_dir / ".ops").mkdir(parents=True)
    mcp_tools._record_mcp_ledger_event(
        plugin_dir,
        "fractalpus_status",
        execution_id="exec-plugin-guard",
        effective=True,
        latency_ms=1.2,
    )
    assert not (plugin_dir / ".ops" / "capability_ledger.jsonl").exists()


# ---------------------------------------------------------------------------
# 5. Isolated Pure-Stdlib Hook Canary Regression Guard (python -I -S -B)
# ---------------------------------------------------------------------------


def test_isolated_hook_canary_pure_stdlib_and_lazy_bucket_a(tmp_path: Path) -> None:
    """Verify hooks/ passes pure-stdlib audit and isolated python -I -S -B PreToolUse probes without eager topology imports."""
    from fractalpus.hook_isolation_canary import audit_hooks_pure_stdlib

    assert audit_hooks_pure_stdlib(REPO_ROOT / "hooks") == []

    ws = tmp_path / "isolated_ws"
    (ws / ".git").mkdir(parents=True)
    env = dict(
        os.environ,
        PYTHONPATH="",
        PYTHONNOUSERSITE="1",
        HOME=str(ws),
        USERPROFILE=str(ws),
        PLUGIN_ROOT=str(REPO_ROOT),
        FRACTALPUS_ROOT=str(REPO_ROOT),
        FRACTALPUS_NO_AUTO_PLUGIN_SYNC="1",
        FRACTALPUS_DISABLE_NATIVE_HOOKS="1",
        FRACTALPUS_OPS_DIR=str(ws / ".ops"),
        FRACTALPUS_USER_CONFIG=str(ws / "config.json"),
    )
    dispatcher_script = str(REPO_ROOT / "hooks" / "pre_tool_use_dispatcher.py")
    secret_token = "ghp_" + ("x" * 36)
    forbidden_name = "." + "env"

    cases = [
        ("benign_command", "allow", "run_command", {"CommandLine": "echo hello"}),
        ("benign_edit", "allow", "edit_file", {"file_path": "README.md", "content": "hello world"}),
        ("secret_command", "deny", "run_command", {"CommandLine": f"echo {secret_token}"}),
        ("forbidden_write", "deny", "write_file", {"file_path": forbidden_name, "content": "NAME=value"}),
    ]
    for name, expected, tool, args in cases:
        payload = {
            "cwd": str(ws),
            "workspacePaths": [str(ws)],
            "level": "L3",
            "toolCall": {"name": tool, "args": args},
        }
        proc = subprocess.run(
            [sys.executable, "-I", "-S", "-B", dispatcher_script],
            cwd=str(ws),
            env=env,
            input=json.dumps(payload).encode("utf-8"),
            capture_output=True,
            timeout=20,
            check=False,
        )
        assert proc.returncode == 0, f"{name} exited {proc.returncode}: {proc.stderr.decode(errors='replace')}"
        resp = json.loads(proc.stdout.decode("utf-8"))
        assert isinstance(resp, dict), f"{name} returned non-dict: {resp!r}"
        decision = str(resp.get("decision") or "").strip().lower()
        if expected == "deny":
            assert decision in {"deny", "block"}, f"{name} expected deny, got {resp!r}"
        else:
            assert decision == "allow", f"{name} expected allow, got {resp!r}"

    # Verify _run_bucket_a_secret_scan loads ONLY octopus_quality_reflex_guard (never eager fractal_topology_guard).
    probe_code = (
        "import importlib.util, json, sys\n"
        f"spec = importlib.util.spec_from_file_location('ptud_probe', {dispatcher_script!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "env = mod._get_envelope()\n"
        f"payload = {{'cwd': {str(ws)!r}, 'toolCall': {{'name': 'run_command', 'args': {{'CommandLine': 'echo {secret_token}'}}}}}}\n"
        "ev = env.parse_hook_event(payload, default_event=env.EventType.PRE_TOOL_USE)\n"
        "res = mod._run_bucket_a_secret_scan(ev, env, payload=payload)\n"
        "print(json.dumps({'decision': (res or {}).get('decision'), 'topo_loaded': 'hooks.fractal_topology_guard' in sys.modules}))\n"
    )
    lazy_proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", probe_code],
        cwd=str(ws),
        env=env,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert lazy_proc.returncode == 0, lazy_proc.stderr.decode(errors="replace")
    lazy_out = json.loads(lazy_proc.stdout.decode("utf-8"))
    assert lazy_out["decision"] == "deny"
    assert lazy_out["topo_loaded"] is False


def test_upgrade_cell_wires_local_main_and_dispatcher_accepts_both_sha256sums_names(
    tmp_path: Path,
) -> None:
    """Both upgrade_cmd and upgrade_cell accept --local-main, and dispatcher reads SHA256SUMS.txt + fractalpus-native-SHA256SUMS.txt."""
    import argparse
    from fractalpus.commands.cli_cells import upgrade_cell

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    upgrade_cell.register_parser(sub)
    parsed = parser.parse_args(
        ["upgrade", "--local-main", "--repo-root", str(tmp_path), "--skip-native", "--json"]
    )
    assert parsed.local_main is True
    assert parsed.repo_root == str(tmp_path)
    assert parsed.skip_native is True
    assert parsed.json is True

    # --local-main + --check must fail closed with rc=2 in upgrade_cell too.
    bad = parser.parse_args(["upgrade", "--local-main", "--check", "--json"])
    assert upgrade_cell.cmd_upgrade(bad) == 2

    # Dispatcher SHA256 lookup must accept both SHA256SUMS.txt and fractalpus-native-SHA256SUMS.txt.
    bin_dir = tmp_path / "native_bin"
    bin_dir.mkdir()
    fake_bin = bin_dir / "fractalpus-native.exe"
    fake_bin.write_bytes(b"native-binary-payload")
    digest = hashlib.sha256(fake_bin.read_bytes()).hexdigest()

    prefixed = bin_dir / "fractalpus-native-SHA256SUMS.txt"
    prefixed.write_text(f"{digest}  fractalpus-native.exe\n", encoding="utf-8")
    assert pre_disp._lookup_expected_sha256_from_sums(fake_bin) == digest

    prefixed.unlink()
    standard = bin_dir / "SHA256SUMS.txt"
    standard.write_text(f"{digest}  fractalpus-native.exe\n", encoding="utf-8")
    assert pre_disp._lookup_expected_sha256_from_sums(fake_bin) == digest
