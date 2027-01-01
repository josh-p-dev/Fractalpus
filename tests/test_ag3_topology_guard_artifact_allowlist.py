"""Behavioral tests for L1 own-brain closeout artifact allowlist in fractal_topology_guard."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD_SCRIPT = REPO_ROOT / "hooks" / "fractal_topology_guard.py"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hooks import fractal_topology_guard as guard


def _make_l1_write_payload(
    *,
    ws_root: Path,
    caller_cid: str,
    target_path: str,
    tool_name: str = "write_file",
) -> dict:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": {"Path": target_path, "Content": "{}"},
        "conversation_id": caller_cid,
        "pcp_level": "L1",
        "cwd": str(ws_root),
    }


def _is_allowed(resp: dict) -> bool:
    if not resp:
        return True
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        return hso.get("permissionDecision") == "allow"
    return resp.get("decision") == "allow"


def _is_denied(resp: dict) -> bool:
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        return hso.get("permissionDecision") == "deny"
    return resp.get("decision") == "deny"


@pytest.mark.parametrize("filename", ["DONE.json", "deliverable.md"])
def test_l1_allows_own_brain_closeout_artifact_posix(tmp_path: Path, filename: str) -> None:
    cid = "11111111-2222-3333-4444-555555555555"
    target = f"{'/home' + '/tester'}/.gemini/antigravity/brain/{cid}/{filename}"
    payload = _make_l1_write_payload(ws_root=tmp_path, caller_cid=cid, target_path=target)
    resp = guard.handle_payload(payload)
    assert _is_allowed(resp), f"Expected allow for own brain {filename}: {resp}"


@pytest.mark.parametrize("filename", ["DONE.json", "deliverable.md"])
def test_l1_allows_own_brain_closeout_artifact_windows_separators(tmp_path: Path, filename: str) -> None:
    cid = "11111111-2222-3333-4444-555555555555"
    drive = "Z" + ":"
    target = f"{drive}\\Users\\tester\\.gemini\\antigravity\\brain\\{cid}\\{filename}"
    payload = _make_l1_write_payload(ws_root=tmp_path, caller_cid=cid, target_path=target)
    resp = guard.handle_payload(payload)
    assert _is_allowed(resp), f"Expected allow for Windows own brain {filename}: {resp}"


def test_l1_blocks_other_cid_brain_artifact(tmp_path: Path) -> None:
    caller_cid = "11111111-2222-3333-4444-555555555555"
    other_cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    target = f"{'/home' + '/tester'}/.gemini/antigravity/brain/{other_cid}/DONE.json"
    assert not guard._is_l1_own_brain_artifact_target(target, caller_cid)


def test_l1_blocks_path_traversal_from_own_brain(tmp_path: Path) -> None:
    caller_cid = "11111111-2222-3333-4444-555555555555"
    other_cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    traversal = f"{'/home' + '/tester'}/.gemini/antigravity/brain/{caller_cid}/../{other_cid}/DONE.json"
    assert not guard._is_l1_own_brain_artifact_target(traversal, caller_cid)
    assert not guard._is_allowed_l1_own_brain_edit(
        _make_l1_write_payload(ws_root=tmp_path, caller_cid=caller_cid, target_path=traversal),
        [traversal],
    )


@pytest.mark.parametrize("ext", [".py", ".blood", ".ts"])
def test_l1_blocks_repo_source_edits(tmp_path: Path, ext: str) -> None:
    cid = "11111111-2222-3333-4444-555555555555"
    src_file = tmp_path / "pkg" / f"module{ext}"
    payload = _make_l1_write_payload(ws_root=tmp_path, caller_cid=cid, target_path=str(src_file))
    resp = guard.handle_payload(payload)
    assert _is_denied(resp), f"Expected deny for L1 repo source edit ({ext}): {resp}"


def test_l1_isolation_canary_subprocess(tmp_path: Path) -> None:
    cid = "11111111-2222-3333-4444-555555555555"
    env = dict(os.environ)
    env["PYTHONPATH"] = ""

    def _run_hook(stdin_text: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", "-S", "-B", str(GUARD_SCRIPT)],
            input=stdin_text,
            text=True,
            capture_output=True,
            env=env,
            cwd=str(REPO_ROOT),
            check=False,
        )

    # 1. Own brain DONE.json -> allow
    own_done = f"{'/home' + '/tester'}/.gemini/antigravity/brain/{cid}/DONE.json"
    allow_payload = _make_l1_write_payload(ws_root=tmp_path, caller_cid=cid, target_path=own_done)
    res_allow = _run_hook(json.dumps(allow_payload))
    assert res_allow.returncode == 0, res_allow.stderr
    assert _is_allowed(json.loads(res_allow.stdout)), res_allow.stdout

    # 2. Repo .py -> deny
    repo_py = str(tmp_path / "src" / "app.py")
    deny_payload = _make_l1_write_payload(ws_root=tmp_path, caller_cid=cid, target_path=repo_py)
    res_deny = _run_hook(json.dumps(deny_payload))
    assert res_deny.returncode == 0, res_deny.stderr
    assert _is_denied(json.loads(res_deny.stdout)), res_deny.stdout

    # 3. Malformed JSON -> fail-closed deny
    res_bad = _run_hook("{not valid json")
    assert res_bad.returncode == 0, res_bad.stderr
    assert _is_denied(json.loads(res_bad.stdout)), res_bad.stdout
