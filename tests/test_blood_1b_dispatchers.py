"""End-to-end dispatcher tests for the native Blood hook binary (`fractalpus-hooks`).

All tests invoke real subprocesses (`blood.exe` and the compiled release `.exe`)
with `PYTHONPATH=""`. Zero mocks, monkeypatches, or synthetic stubs are used.

When `fractalpus-native/hooks/package.blood` is not yet merged into this tree,
the compiled-binary E2E tests skip cleanly with an explicit reason while
`test_blood_toolchain_version_smoke` still runs against the host Blood binary.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BLOOD_HOOKS_DIR = REPO_ROOT / "fractalpus-native" / "hooks"
BLOOD_PACKAGE_MANIFEST = BLOOD_HOOKS_DIR / "package.blood"
PINNED_BLOOD_BIN = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")

# Secret test fixtures (synthetic, non-production strings matching Bucket A rules).
FAKE_ANTHROPIC_KEY = "sk-" + "ant-api03-1234567890abcdef"
FAKE_GHP_TOKEN_LONG = "ghp" + "_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
FAKE_GHP_TOKEN_FILE = "ghp" + "_1234567890abcdefghij1234567890"


def _discover_blood_bin() -> Path | None:
    """Locate `blood.exe` via env var, PATH, or pinned workstation path."""
    env_override = os.environ.get("FRACTALPUS_BLOOD_BIN", "").strip()
    if env_override:
        candidate = Path(env_override)
        if candidate.is_file():
            return candidate
    which_hit = shutil.which("blood")
    if which_hit:
        candidate = Path(which_hit)
        if candidate.is_file():
            return candidate
    if PINNED_BLOOD_BIN.is_file():
        return PINNED_BLOOD_BIN
    return None


def _base_env(env_extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a clean subprocess environment with `PYTHONPATH=""`."""
    env = os.environ.copy()
    env["PYTHONPATH"] = ""
    if env_extra:
        env.update(env_extra)
    return env


def run_blood_hook(
    exe: Path,
    subcommand: str | None,
    payload_or_raw: dict[str, Any] | str | bytes,
    cwd: Path | str | None = None,
    env_extra: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any] | str, str]:
    """Execute the compiled Blood hook `.exe` subprocess and decode stdout.

    Returns `(returncode, stdout_json_or_text, stderr)`.
    """
    cmd: list[str] = [str(exe)]
    if subcommand is not None:
        cmd.append(subcommand)

    if isinstance(payload_or_raw, bytes):
        stdin_bytes = payload_or_raw
    elif isinstance(payload_or_raw, str):
        stdin_bytes = payload_or_raw.encode("utf-8")
    else:
        stdin_bytes = json.dumps(payload_or_raw, separators=(",", ":")).encode("utf-8")

    proc = subprocess.run(
        cmd,
        input=stdin_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(cwd) if cwd is not None else None,
        env=_base_env(env_extra),
        timeout=15,
        check=False,
    )
    stdout_text = proc.stdout.decode("utf-8", errors="replace").strip()
    stderr_text = proc.stderr.decode("utf-8", errors="replace")
    parsed: dict[str, Any] | str = stdout_text
    if stdout_text.startswith("{") or stdout_text.startswith("["):
        try:
            loaded = json.loads(stdout_text)
            if isinstance(loaded, dict):
                parsed = loaded
        except (json.JSONDecodeError, ValueError):
            parsed = stdout_text
    return proc.returncode, parsed, stderr_text


def _is_deny(resp: dict[str, Any] | str) -> bool:
    if not isinstance(resp, dict):
        return False
    if str(resp.get("decision") or "").strip().lower() == "deny":
        return True
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        if str(hso.get("permissionDecision") or "").strip().lower() == "deny":
            return True
        if str(hso.get("decision") or "").strip().lower() == "deny":
            return True
    return False


def _is_allow(resp: dict[str, Any] | str) -> bool:
    if not isinstance(resp, dict):
        return False
    if _is_deny(resp):
        return False
    decision = str(resp.get("decision") or "").strip().lower()
    return decision in ("allow", "")


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _extract_additional_context(resp: dict[str, Any] | str) -> str:
    if not isinstance(resp, dict):
        return ""
    parts: list[str] = []
    ac = resp.get("additionalContext")
    if isinstance(ac, str) and ac:
        parts.append(ac)
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        hac = hso.get("additionalContext")
        if isinstance(hac, str) and hac:
            parts.append(hac)
    return "\n".join(parts)


@pytest.fixture(scope="session")
def blood_bin() -> Path:
    found = _discover_blood_bin()
    if found is None:
        pytest.skip(
            "blood.exe not found via FRACTALPUS_BLOOD_BIN, PATH, or "
            f"{PINNED_BLOOD_BIN}"
        )
    return found


@pytest.fixture(scope="session")
def blood_hooks_exe(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Compile `fractalpus_hooks.main` once per session into an isolated temp DB."""
    found_blood = _discover_blood_bin()
    if found_blood is None:
        pytest.skip(
            "blood.exe not found via FRACTALPUS_BLOOD_BIN, PATH, or "
            f"{PINNED_BLOOD_BIN}"
        )
    if not BLOOD_PACKAGE_MANIFEST.is_file():
        pytest.skip(
            f"Blood hooks package not yet present at {BLOOD_PACKAGE_MANIFEST}"
        )

    build_dir = tmp_path_factory.mktemp("blood_1b_build")
    tmp_db = build_dir / "fractalpus_hooks_test.db"
    exe_name = "fractalpus-hooks.exe" if os.name == "nt" else "fractalpus-hooks"
    tmp_exe = build_dir / exe_name

    compile_cmd = [
        str(found_blood),
        "build",
        "fractalpus_hooks.main",
        "--release",
        "--db",
        str(tmp_db),
        "-o",
        str(tmp_exe),
    ]
    try:
        proc = subprocess.run(
            compile_cmd,
            cwd=str(BLOOD_HOOKS_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_base_env(),
            timeout=180,
            check=False,
        )
        if proc.returncode != 0 or not tmp_exe.is_file():
            stdout_s = proc.stdout.decode("utf-8", errors="replace")
            stderr_s = proc.stderr.decode("utf-8", errors="replace")
            pytest.fail(
                f"Blood release build failed (rc={proc.returncode}):\n"
                f"CMD: {' '.join(compile_cmd)}\n"
                f"STDOUT:\n{stdout_s}\nSTDERR:\n{stderr_s}"
            )
        yield tmp_exe
    finally:
        prune_cmd = [str(found_blood), "cache", "prune", "--db", str(tmp_db)]
        subprocess.run(
            prune_cmd,
            cwd=str(BLOOD_HOOKS_DIR),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=_base_env(),
            timeout=60,
            check=False,
        )


def test_blood_toolchain_version_smoke(blood_bin: Path) -> None:
    """Always-running smoke test verifying the host Blood CLI responds."""
    proc = subprocess.run(
        [str(blood_bin), "--version"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_base_env(),
        timeout=15,
        check=False,
    )
    combined = (
        proc.stdout.decode("utf-8", errors="replace")
        + "\n"
        + proc.stderr.decode("utf-8", errors="replace")
    )
    assert proc.returncode == 0, f"blood --version failed: {combined}"
    assert "blood" in combined.lower(), f"unexpected --version output: {combined}"


def test_blood_hooks_version_flag(blood_hooks_exe: Path) -> None:
    """Compiled binary prints `fractalpus-hooks 0.1.0` and exits 0."""
    proc = subprocess.run(
        [str(blood_hooks_exe), "--version"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_base_env(),
        timeout=15,
        check=False,
    )
    stdout_text = proc.stdout.decode("utf-8", errors="replace")
    stderr_text = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, f"--version failed: rc={proc.returncode} stderr={stderr_text}"
    assert "fractalpus-hooks" in stdout_text
    assert "0.1.0" in stdout_text


def test_pre_tool_use_topology_guard_l0_l1_direct_edit_deny_and_ops_allow(
    blood_hooks_exe: Path, tmp_path: Path
) -> None:
    """L0 and L1 cannot directly edit source files, while L1 may write `.ops/CURRENT.md`."""
    ws = tmp_path / "ws_topo_edit"
    ws.mkdir()
    _write_json(
        ws / ".ops" / "shifts" / "cid-l0.json",
        {"level": "L0", "role": "commander"},
    )
    _write_json(
        ws / ".ops" / "shifts" / "cid-l1.json",
        {"level": "L1", "role": "builder"},
    )

    for cid, tool, target in (
        ("cid-l0", "edit_file", str(ws / "src" / "app.py")),
        ("cid-l0", "write_file", str(ws / "src" / "app.py")),
        ("cid-l1", "edit_file", str(ws / "src" / "app.py")),
        ("cid-l1", "write_file", str(ws / "src" / "app.py")),
    ):
        payload = {
            "conversationId": cid,
            "workspacePaths": [str(ws)],
            "toolCall": {
                "name": tool,
                "args": {"Path": target, "Content": "print('direct edit')\n"},
            },
        }
        rc, out, err = run_blood_hook(blood_hooks_exe, "pre-tool-use", payload, cwd=ws)
        assert rc == 0, f"stderr={err}"
        assert _is_deny(out), f"expected deny for {cid} {tool} on {target}, got: {out}"

    ops_payload = {
        "conversationId": "cid-l1",
        "workspacePaths": [str(ws)],
        "toolCall": {
            "name": "write_file",
            "args": {"Path": str(ws / ".ops" / "CURRENT.md"), "Content": "# Status\n"},
        },
    }
    rc, out, err = run_blood_hook(blood_hooks_exe, "pre-tool-use", ops_payload, cwd=ws)
    assert rc == 0, f"stderr={err}"
    assert _is_allow(out), f"expected allow for L1 write to .ops/CURRENT.md, got: {out}"


def test_pre_tool_use_topology_guard_swarm_schedule_subagent_deny(
    blood_hooks_exe: Path, tmp_path: Path
) -> None:
    """L0/L1/L2 deny swarm/schedule/research-subagent; L3 allows swarm and research subagent."""
    ws = tmp_path / "ws_topo_fanout"
    ws.mkdir()
    for lvl in ("L0", "L1", "L2", "L3"):
        _write_json(
            ws / ".ops" / "shifts" / f"cid-{lvl.lower()}.json",
            {"level": lvl, "role": "coord"},
        )

    denied_tools = (
        ("swarm", {"action": "add", "name": "worker", "brief": "do work"}),
        ("schedule", {"DurationSeconds": 60, "Prompt": "check"}),
        ("invoke_subagent", {"TypeName": "research", "Task": "investigate"}),
    )

    for lvl in ("L0", "L1", "L2"):
        cid = f"cid-{lvl.lower()}"
        for tool_name, args in denied_tools:
            payload = {
                "conversationId": cid,
                "workspacePaths": [str(ws)],
                "toolCall": {"name": tool_name, "args": args},
            }
            rc, out, err = run_blood_hook(blood_hooks_exe, "pre-tool-use", payload, cwd=ws)
            assert rc == 0, f"stderr={err}"
            assert _is_deny(out), f"expected deny for {lvl} {tool_name}, got: {out}"

    for tool_name, args in (
        ("swarm", {"action": "add", "name": "worker", "brief": "do work"}),
        ("invoke_subagent", {"TypeName": "research", "Task": "investigate"}),
    ):
        payload = {
            "conversationId": "cid-l3",
            "workspacePaths": [str(ws)],
            "toolCall": {"name": tool_name, "args": args},
        }
        rc, out, err = run_blood_hook(blood_hooks_exe, "pre-tool-use", payload, cwd=ws)
        assert rc == 0, f"stderr={err}"
        assert _is_allow(out), f"expected allow for L3 {tool_name}, got: {out}"


def _write_mixed_inbox(inbox_path: Path) -> None:
    records = [
        {
            "envelope": {
                "envelope_id": "env-urgent-1",
                "priority": "URGENT",
                "kind": "ALERT",
                "sender_role": "L0",
                "sender_slot": "commander",
                "message": f"Immediate escalation token={FAKE_GHP_TOKEN_LONG}",
            },
            "idempotency_key": "idem-urgent-1",
        },
        {
            "envelope": {
                "envelope_id": "env-high-1",
                "priority": "HIGH",
                "kind": "BLOCKED",
                "sender_role": "L2",
                "sender_slot": "feature",
                "message": "Blocked waiting on interface lock",
            },
            "idempotency_key": "idem-high-1",
        },
        {
            "envelope": {
                "envelope_id": "env-normal-1",
                "priority": "NORMAL",
                "kind": "INFO",
                "sender_role": "L3",
                "sender_slot": "worker",
                "message": "Normal progress update",
            },
            "idempotency_key": "idem-normal-1",
        },
        {
            "envelope": {
                "envelope_id": "env-digest-1",
                "priority": "DIGEST",
                "kind": "SUMMARY",
                "sender_role": "L3",
                "sender_slot": "digest",
                "message": "Digest summary note",
            },
            "idempotency_key": "idem-digest-1",
        },
    ]
    inbox_path.parent.mkdir(parents=True, exist_ok=True)
    inbox_path.write_text(
        "\n".join(json.dumps(r, separators=(",", ":")) for r in records) + "\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize("subcommand", ["post-tool-use", "pre-tool-use"])
def test_pre_and_post_tool_use_urgent_bus_inbox_drain_and_redaction(
    blood_hooks_exe: Path, tmp_path: Path, subcommand: str
) -> None:
    """Drains URGENT/HIGH records with secret redaction while preserving NORMAL/DIGEST lines."""
    ws = tmp_path / f"ws_inbox_{subcommand}"
    ws.mkdir()
    cid = "inbox-test-cid-1"
    inbox_path = ws / ".ops" / "bus_inbox" / f"{cid}.jsonl"
    _write_mixed_inbox(inbox_path)

    payload = {
        "conversationId": cid,
        "workspacePaths": [str(ws)],
        "toolCall": {"name": "read_file", "args": {"Path": str(ws / "README.md")}},
    }
    rc, out, err = run_blood_hook(blood_hooks_exe, subcommand, payload, cwd=ws)
    assert rc == 0, f"stderr={err}"
    assert isinstance(out, dict), f"expected JSON dict, got: {out!r}"

    ctx = _extract_additional_context(out)
    assert "[COMMS-V2-INBOX]" in ctx, f"missing [COMMS-V2-INBOX] in {subcommand} output: {out}"
    assert FAKE_GHP_TOKEN_LONG not in ctx, f"secret token leaked unredacted in {subcommand}: {ctx}"

    remaining = inbox_path.read_text(encoding="utf-8").splitlines()
    remaining_ids = []
    for line in remaining:
        stripped = line.strip()
        if not stripped:
            continue
        obj = json.loads(stripped)
        env_obj = obj.get("envelope", obj)
        remaining_ids.append(env_obj.get("envelope_id"))

    assert "env-urgent-1" not in remaining_ids
    assert "env-high-1" not in remaining_ids
    assert "env-normal-1" in remaining_ids
    assert "env-digest-1" in remaining_ids

    # Absent `.ops/bus_inbox/` must be a zero-error fail-open no-op.
    empty_ws = tmp_path / f"ws_no_inbox_{subcommand}"
    empty_ws.mkdir()
    noop_payload = {
        "conversationId": "no-inbox-cid",
        "workspacePaths": [str(empty_ws)],
        "toolCall": {"name": "read_file", "args": {"Path": str(empty_ws / "README.md")}},
    }
    rc2, out2, err2 = run_blood_hook(blood_hooks_exe, subcommand, noop_payload, cwd=empty_ws)
    assert rc2 == 0, f"stderr={err2}"
    assert out2 in ({}, {"decision": "allow"}), f"expected fail-open no-op, got: {out2}"


def test_post_tool_use_done_json_auto_push_trigger(
    blood_hooks_exe: Path, tmp_path: Path
) -> None:
    """Writing DONE.json with sibling pcp_card.json spools a [DONE] URGENT envelope for parent."""
    ws = tmp_path / "ws_done_push"
    run_dir = ws / ".ops" / "runs" / "child_run"
    run_dir.mkdir(parents=True)

    _write_json(
        run_dir / "pcp_card.json",
        {
            "conversation_id": "child-cid-1",
            "parent_conversation_id": "parent-cid-1",
            "level": "L3",
            "slot": "l3_slot",
        },
    )
    done_path = run_dir / "DONE.json"
    _write_json(done_path, {"status": "done", "summary": "completed"})

    payload = {
        "conversationId": "child-cid-1",
        "workspacePaths": [str(ws)],
        "toolCall": {
            "name": "write_file",
            "args": {"Path": str(done_path), "Content": json.dumps({"status": "done", "summary": "completed"})},
        },
    }
    rc, out, err = run_blood_hook(blood_hooks_exe, "post-tool-use", payload, cwd=ws)
    assert rc == 0, f"stderr={err}"
    assert isinstance(out, dict), f"expected JSON dict, got: {out!r}"

    comms_push = out.get("commsPush")
    ctx = _extract_additional_context(out)
    assert (
        (isinstance(comms_push, dict) and comms_push.get("triggered") is True)
        or "[DONE]" in ctx
    ), f"expected commsPush.triggered=True or [DONE] context, got: {out}"

    parent_inbox = ws / ".ops" / "bus_inbox" / "parent-cid-1.jsonl"
    assert parent_inbox.is_file(), f"parent inbox not created: {parent_inbox}"
    inbox_text = parent_inbox.read_text(encoding="utf-8")
    assert "[DONE]" in inbox_text, f"missing [DONE] marker in parent inbox: {inbox_text}"
    assert "URGENT" in inbox_text.upper(), f"missing URGENT priority in parent inbox: {inbox_text}"
    assert "child-cid-1" in inbox_text, f"missing child-cid-1 in parent inbox: {inbox_text}"


def test_pre_invocation_topology_banner_antigravity_and_codex(
    blood_hooks_exe: Path, tmp_path: Path
) -> None:
    """PreInvocation returns harness-native topology guard banners for Antigravity and Codex/Claude."""
    ws = tmp_path / "ws_pre_inv"
    ws.mkdir()
    _write_json(
        ws / ".ops" / "shifts" / "cid-l2.json",
        {"level": "L2", "role": "feature"},
    )

    ag_payload = {
        "conversationId": "cid-l2",
        "workspacePaths": [str(ws)],
        "invocationNum": 0,
    }
    rc, out, err = run_blood_hook(blood_hooks_exe, "pre-invocation", ag_payload, cwd=ws)
    assert rc == 0, f"stderr={err}"
    assert isinstance(out, dict), f"expected JSON dict, got: {out!r}"
    inject_steps_text = json.dumps(out.get("injectSteps", []))
    assert "[FRACTAL-TOPOLOGY GUARD]" in inject_steps_text, f"unexpected Antigravity banner: {out}"
    assert "L2" in inject_steps_text, f"missing L2 level in Antigravity banner: {out}"

    codex_payload = {
        "session_id": "cid-l2",
        "cwd": str(ws),
        "hook_event_name": "PreInvocation",
        "invocationNum": 0,
    }
    rc2, out2, err2 = run_blood_hook(blood_hooks_exe, "pre-invocation", codex_payload, cwd=ws)
    assert rc2 == 0, f"stderr={err2}"
    assert isinstance(out2, dict), f"expected JSON dict, got: {out2!r}"
    hso = out2.get("hookSpecificOutput")
    assert isinstance(hso, dict), f"missing hookSpecificOutput: {out2}"
    assert hso.get("hookEventName") == "PreInvocation", f"wrong hookEventName: {hso}"
    codex_ac = str(hso.get("additionalContext") or "")
    assert "[FRACTAL-TOPOLOGY GUARD]" in codex_ac, f"unexpected Codex banner: {out2}"
    assert "L2" in codex_ac, f"missing L2 level in Codex banner: {out2}"


def test_standalone_zero_config_bucket_a_enforcement(
    blood_hooks_exe: Path, tmp_path: Path
) -> None:
    """Empty workspace with ZERO `.ops/fractalpus.json` still enforces Bucket A safety rails."""
    empty_ws = tmp_path / "ws_zero_config"
    empty_ws.mkdir()

    denied_cases = [
        (
            "inline_secret_run_command",
            {"toolCall": {"name": "run_command", "args": {"CommandLine": f"echo {FAKE_ANTHROPIC_KEY}"}}},
        ),
        (
            "inline_secret_write_file",
            {
                "toolCall": {
                    "name": "write_file",
                    "args": {
                        "Path": str(empty_ws / "config.env.txt"),
                        "Content": f"API_KEY={FAKE_GHP_TOKEN_FILE}\n",
                    },
                }
            },
        ),
        (
            "read_ssh_id_rsa",
            {"toolCall": {"name": "read_file", "args": {"Path": str(empty_ws / ".ssh" / "id_rsa")}}},
        ),
        (
            "read_id_ed25519",
            {"toolCall": {"name": "read_file", "args": {"Path": str(empty_ws / "id_ed25519")}}},
        ),
        (
            "read_aws_credentials",
            {"toolCall": {"name": "read_file", "args": {"Path": str(empty_ws / ".aws" / "credentials")}}},
        ),
        (
            "read_credentials_json",
            {"toolCall": {"name": "read_file", "args": {"Path": str(empty_ws / "credentials.json")}}},
        ),
        (
            "stage_cul_capture_png",
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "git add desktop.cul-capture.png"}}},
        ),
        (
            "stage_cul_capture_mp4",
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "git add recording.cul-capture.mp4"}}},
        ),
        (
            "stage_ops_captures_frame",
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "git add .ops/captures/frame.png"}}},
        ),
    ]

    for label, payload in denied_cases:
        for subcmd in ("safety", "pre-tool-use"):
            rc, out, err = run_blood_hook(blood_hooks_exe, subcmd, payload, cwd=empty_ws)
            assert rc == 0, f"{label}/{subcmd} stderr={err}"
            assert _is_deny(out), f"{label}/{subcmd} expected DENY, got: {out}"

    allowed_cases = [
        (
            "read_readme",
            {"toolCall": {"name": "read_file", "args": {"Path": str(empty_ws / "README.md")}}},
        ),
        (
            "git_status",
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}},
        ),
    ]

    for label, payload in allowed_cases:
        for subcmd in ("safety", "pre-tool-use"):
            rc, out, err = run_blood_hook(blood_hooks_exe, subcmd, payload, cwd=empty_ws)
            assert rc == 0, f"{label}/{subcmd} stderr={err}"
            assert _is_allow(out), f"{label}/{subcmd} expected ALLOW, got: {out}"
