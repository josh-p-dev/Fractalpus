"""Live Antigravity PreInvocation hook + MCP tests for PromptVault."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from fractalpus.mcp_server.server import MCPServer
from fractalpus.prompts import get_builtin_preset

REPO_ROOT = Path(__file__).resolve().parents[1]
DISPATCHER_PATH = REPO_ROOT / "hooks" / "pre_invocation_dispatcher.py"
ALLOWED_TOP_LEVEL_KEYS = {"injectSteps", "terminationBehavior"}


def _run_dispatcher(
    payload: dict[str, Any],
    *,
    cwd: Path,
    global_dir: Path,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = ""
    env["FRACTALPUS_PROMPTS_GLOBAL_DIR"] = str(global_dir)
    return subprocess.run(
        [sys.executable, str(DISPATCHER_PATH)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=str(cwd),
        env=env,
        timeout=20,
        check=False,
    )


def _find_prompt_vault_steps(data: dict[str, Any]) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for step in data.get("injectSteps") or ():
        if isinstance(step, dict):
            sm_obj = step.get("systemMessage")
            if isinstance(sm_obj, dict) and "[PromptVault]" in str(
                sm_obj.get("systemMessage") or ""
            ):
                steps.append(sm_obj)
    return steps


def test_antigravity_pre_invocation_schema_and_ambition_maxx(tmp_path: Path) -> None:
    global_dir = tmp_path / "global_prompts"
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    ambition = get_builtin_preset("AmbitionMaxx")
    assert ambition is not None

    payload = {
        "conversationId": "test-cid",
        "lastUserInput": "Use @prompt:AmbitionMaxx on this",
        "invocationNum": 0,
        "cwd": str(repo_dir),
        "workspacePaths": [str(repo_dir)],
        "hookEventName": "PreInvocation",
    }
    proc = _run_dispatcher(payload, cwd=repo_dir, global_dir=global_dir)
    assert proc.returncode == 0, proc.stderr

    data = json.loads(proc.stdout)
    assert set(data.keys()).issubset(ALLOWED_TOP_LEVEL_KEYS)

    pv_steps = _find_prompt_vault_steps(data)
    assert len(pv_steps) == 1
    msg = pv_steps[0]["systemMessage"]
    assert ambition.content.strip() in msg
    assert "[PromptVault]" in msg

    meta = pv_steps[0].get("metadata")
    assert isinstance(meta, dict)
    user_md = meta.get("user_markdown")
    assert isinstance(user_md, str) and "[PromptVault]" in user_md
    assert "AmbitionMaxx" in user_md


def test_antigravity_pre_invocation_debounce_followup_turn(tmp_path: Path) -> None:
    global_dir = tmp_path / "global_prompts"
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()

    payload = {
        "conversationId": "test-cid",
        "lastUserInput": "Use @prompt:AmbitionMaxx on this",
        "invocationNum": 1,
        "cwd": str(repo_dir),
        "workspacePaths": [str(repo_dir)],
        "hookEventName": "PreInvocation",
    }
    proc = _run_dispatcher(payload, cwd=repo_dir, global_dir=global_dir)
    assert proc.returncode == 0, proc.stderr
    assert "[PromptVault]" not in proc.stdout


def test_antigravity_custom_rule_resolved_via_cwd_and_workspace_paths(
    tmp_path: Path,
) -> None:
    global_dir = tmp_path / "global_prompts"
    repo_dir = tmp_path / "repo"
    other_cwd = tmp_path / "other_cwd"
    prompts_dir = repo_dir / ".ops" / "prompts"
    prompts_dir.mkdir(parents=True)
    other_cwd.mkdir()

    rule_body = "Always enforce CustomRule invariants before merging."
    (prompts_dir / "CustomRule.md").write_text(f"{rule_body}\n", encoding="utf-8")

    # 1. Resolved via cwd
    proc_cwd = _run_dispatcher(
        {
            "conversationId": "test-cid-cwd",
            "lastUserInput": "Apply @prompt:CustomRule now",
            "invocationNum": 0,
            "cwd": str(repo_dir),
            "hookEventName": "PreInvocation",
        },
        cwd=other_cwd,
        global_dir=global_dir,
    )
    assert proc_cwd.returncode == 0, proc_cwd.stderr
    data_cwd = json.loads(proc_cwd.stdout)
    assert set(data_cwd.keys()).issubset(ALLOWED_TOP_LEVEL_KEYS)
    pv_cwd = _find_prompt_vault_steps(data_cwd)
    assert len(pv_cwd) == 1
    assert rule_body in pv_cwd[0]["systemMessage"]

    # 2. Resolved via workspacePaths[0] when cwd is absent
    proc_ws = _run_dispatcher(
        {
            "conversationId": "test-cid-ws",
            "lastUserInput": "Apply @prompt:CustomRule now",
            "invocationNum": 0,
            "workspacePaths": [str(repo_dir)],
            "hookEventName": "PreInvocation",
        },
        cwd=other_cwd,
        global_dir=global_dir,
    )
    assert proc_ws.returncode == 0, proc_ws.stderr
    data_ws = json.loads(proc_ws.stdout)
    assert set(data_ws.keys()).issubset(ALLOWED_TOP_LEVEL_KEYS)
    pv_ws = _find_prompt_vault_steps(data_ws)
    assert len(pv_ws) == 1
    assert rule_body in pv_ws[0]["systemMessage"]


def test_mcp_server_prompt_vault_end_to_end(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    prompts_dir = repo_dir / ".ops" / "prompts"
    prompts_dir.mkdir(parents=True)
    rule_body = "MCP CustomRule body text."
    (prompts_dir / "CustomRule.md").write_text(f"{rule_body}\n", encoding="utf-8")

    server = MCPServer(repo_root=repo_dir, profile="core8")

    # prompts/list
    p_list = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "prompts/list"})
    assert p_list is not None
    p_names = {p["name"] for p in p_list["result"]["prompts"]}
    assert "AmbitionMaxx" in p_names
    assert "CustomRule" in p_names

    # prompts/get (plain and @prompt: prefix)
    p_get = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "prompts/get",
            "params": {"name": "@prompt:CustomRule"},
        }
    )
    assert p_get is not None
    assert rule_body in p_get["result"]["messages"][0]["content"]["text"]

    # resources/list
    r_list = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
    assert r_list is not None
    r_uris = {r["uri"] for r in r_list["result"]["resources"]}
    assert "prompt://AmbitionMaxx" in r_uris
    assert "prompt://CustomRule" in r_uris

    # resources/read
    r_read = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "resources/read",
            "params": {"uri": "prompt://CustomRule"},
        }
    )
    assert r_read is not None
    assert r_read["result"]["contents"][0]["mimeType"] == "text/markdown"
    assert rule_body in r_read["result"]["contents"][0]["text"]


def test_antigravity_trailing_punctuation_resolves_cleanly(tmp_path: Path) -> None:
    global_dir = tmp_path / "global_prompts"
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    ambition = get_builtin_preset("AmbitionMaxx")
    assert ambition is not None

    for idx, prompt_text in enumerate(
        (
            "Please apply @prompt:AmbitionMaxx.",
            "Please apply @prompt:AmbitionMaxx...",
            "Use @prompt:AmbitionMaxx, then ship it.",
        )
    ):
        proc = _run_dispatcher(
            {
                "conversationId": f"test-cid-punct-{idx}",
                "lastUserInput": prompt_text,
                "invocationNum": 0,
                "cwd": str(repo_dir),
                "workspacePaths": [str(repo_dir)],
                "hookEventName": "PreInvocation",
            },
            cwd=repo_dir,
            global_dir=global_dir,
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        pv_steps = _find_prompt_vault_steps(data)
        assert len(pv_steps) == 1
        msg = pv_steps[0]["systemMessage"]
        assert ambition.content.strip() in msg
        assert "Unknown @prompt:" not in msg


def test_antigravity_repeat_last_user_input_dedup_and_post_compact_bypass(
    tmp_path: Path,
) -> None:
    global_dir = tmp_path / "global_prompts"
    repo_dir = tmp_path / "repo"
    (repo_dir / ".ops").mkdir(parents=True)

    base_payload = {
        "conversationId": "test-cid-dedup",
        "lastUserInput": "Run with @prompt:AmbitionMaxx.",
        "invocationNum": 0,
        "cwd": str(repo_dir),
        "workspacePaths": [str(repo_dir)],
        "hookEventName": "PreInvocation",
    }

    # 1. First invocation injects
    proc1 = _run_dispatcher(base_payload, cwd=repo_dir, global_dir=global_dir)
    assert proc1.returncode == 0, proc1.stderr
    assert len(_find_prompt_vault_steps(json.loads(proc1.stdout))) == 1

    # 2. Repeat with identical lastUserInput and same conversationId -> deduplicated
    proc2 = _run_dispatcher(base_payload, cwd=repo_dir, global_dir=global_dir)
    assert proc2.returncode == 0, proc2.stderr
    assert "[PromptVault]" not in proc2.stdout

    # 3. New lastUserInput -> re-injects
    new_payload = dict(base_payload, lastUserInput="Now also apply @prompt:AmbitionMaxx!")
    proc3 = _run_dispatcher(new_payload, cwd=repo_dir, global_dir=global_dir)
    assert proc3.returncode == 0, proc3.stderr
    assert len(_find_prompt_vault_steps(json.loads(proc3.stdout))) == 1

    # 4. Same lastUserInput with postCompact=True -> re-injects
    compact_payload = dict(new_payload, postCompact=True)
    proc4 = _run_dispatcher(compact_payload, cwd=repo_dir, global_dir=global_dir)
    assert proc4.returncode == 0, proc4.stderr
    assert len(_find_prompt_vault_steps(json.loads(proc4.stdout))) == 1


def test_ghost_hands_auto_route_ignores_readme_prose_and_triggers_on_genuine_gui(
    tmp_path: Path,
) -> None:
    global_dir = tmp_path / "global_prompts"
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()

    readme_prose = (
        "# Project README\n\n"
        "> Quoted mention of desktop and browser automation.\n\n"
        "The docs mention 'desktop' and \"browser\" modes.\n\n"
        "```bash\n"
        "open chrome http://localhost:3000\n"
        "```\n"
    )
    proc_readme = _run_dispatcher(
        {
            "conversationId": "test-cid-gh-readme",
            "lastUserInput": readme_prose,
            "invocationNum": 0,
            "cwd": str(repo_dir),
            "workspacePaths": [str(repo_dir)],
            "hookEventName": "PreInvocation",
        },
        cwd=repo_dir,
        global_dir=global_dir,
    )
    assert proc_readme.returncode == 0, proc_readme.stderr
    assert "[GHOST HANDS AUTO-ROUTE" not in proc_readme.stdout

    proc_gui = _run_dispatcher(
        {
            "conversationId": "test-cid-gh-gui",
            "lastUserInput": "Open Chrome and verify the checkout form at http://localhost:3000",
            "invocationNum": 0,
            "cwd": str(repo_dir),
            "workspacePaths": [str(repo_dir)],
            "hookEventName": "PreInvocation",
        },
        cwd=repo_dir,
        global_dir=global_dir,
    )
    assert proc_gui.returncode == 0, proc_gui.stderr
    assert "[GHOST HANDS AUTO-ROUTE" in proc_gui.stdout
    assert "surface=browser" in proc_gui.stdout
