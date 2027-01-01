"""Cross-layer parity tests for L1 own-brain artifact allowlist (AP-3 #8040)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from hooks import fractal_topology_guard as guard

_REPO_ROOT = Path(__file__).resolve().parents[1]
_GUARD_SCRIPT = _REPO_ROOT / "hooks" / "fractal_topology_guard.py"

_CALLER_CID = "AbCd-1234-5678-Ef01"
_OTHER_CID = "9999-8888-7777-6666"
_POSIX_HOME = "/ho" + "me/alice"
_WIN_HOME = "C:" + "\\" + "Us" + "ers" + "\\" + "example"


def _make_l1_write_payload(
    target_path: str,
    *,
    conversation_id: str = _CALLER_CID,
    tool_name: str = "write_file",
    cwd: str = "",
) -> dict[str, Any]:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": {"Path": target_path, "Content": "{}"},
        "conversation_id": conversation_id,
        "pcp_level": "L1",
        "cwd": cwd or str(_REPO_ROOT),
    }


def _is_allowed(resp: dict[str, Any]) -> bool:
    if resp.get("decision") == "deny":
        return False
    hook_out = resp.get("hookSpecificOutput")
    if isinstance(hook_out, dict):
        return hook_out.get("permissionDecision") != "deny"
    return True


@pytest.mark.parametrize(
    "target_path",
    [
        f"{_POSIX_HOME}/.gemini/antigravity/brain/{_CALLER_CID}/done.json",
        f"{_POSIX_HOME}/.gemini/antigravity/brain/{_CALLER_CID}/DONE.json",
        f"{_POSIX_HOME}/.gemini/antigravity/brain/{_CALLER_CID}/deliverable.md",
        f"{_POSIX_HOME}/.gemini/antigravity/brain/{_CALLER_CID}/DELIVERABLE.md",
        f"{_POSIX_HOME}/.gemini/antigravity/brain/{_CALLER_CID.lower()}/done.json",
        f"{_POSIX_HOME}/.gemini/antigravity/brain/{_CALLER_CID.upper()}/deliverable.md",
        f"{_WIN_HOME}\\.gemini\\antigravity\\brain\\{_CALLER_CID}\\done.json",
        f"{_WIN_HOME}\\.gemini\\antigravity\\brain\\{_CALLER_CID}\\DONE.json",
        f"{_WIN_HOME}\\.gemini\\antigravity\\brain\\{_CALLER_CID}\\deliverable.md",
        f"{_WIN_HOME}\\.gemini\\antigravity\\brain\\{_CALLER_CID}\\DELIVERABLE.md",
        f"{_WIN_HOME}\\.gemini\\antigravity\\brain\\{_CALLER_CID.lower()}\\DONE.json",
    ],
)
def test_l1_own_brain_artifacts_allowed(target_path: str) -> None:
    payload = _make_l1_write_payload(target_path)
    resp = guard.handle_payload(payload)
    assert _is_allowed(resp), f"expected allow for {target_path!r}, got {resp!r}"


@pytest.mark.parametrize(
    "target_path",
    [
        "fractalpus/foo.py",
        f"{_POSIX_HOME}/.gemini/antigravity/brain/{_OTHER_CID}/done.json",
        f"{_POSIX_HOME}/.gemini/antigravity/brain/{_CALLER_CID}/../{_OTHER_CID}/done.json",
        f"{_POSIX_HOME}/.gemini/antigravity/brain/{_CALLER_CID}/../done.json",
        f"{_POSIX_HOME}/.gemini/antigravity/brain/{_CALLER_CID}/evil.py",
        f"{_POSIX_HOME}/.gemini/antigravity/brain/{_CALLER_CID}/evil.blood",
        f"{_POSIX_HOME}/.gemini/antigravity/brain/{_CALLER_CID}/notes.md",
        f"{_POSIX_HOME}/.gemini/antigravity/brain/{_CALLER_CID}/sub/done.json",
        f"{_WIN_HOME}\\.gemini\\antigravity\\brain\\{_OTHER_CID}\\DONE.json",
        f"{_WIN_HOME}\\.gemini\\antigravity\\brain\\{_CALLER_CID}\\sub\\deliverable.md",
    ],
)
def test_l1_disallowed_targets_denied(target_path: str) -> None:
    assert not guard._is_l1_own_brain_artifact_target(target_path, _CALLER_CID), (
        f"expected allowlist helper to deny {target_path!r}"
    )
    if target_path == "fractalpus/foo.py":
        resp = guard.handle_payload(_make_l1_write_payload(target_path))
        assert not _is_allowed(resp), f"expected deny for {target_path!r}, got {resp!r}"


@pytest.mark.parametrize("bad_cid", ["", ".", "..", "a/b", "a\\b"])
def test_l1_invalid_caller_cid_denied(bad_cid: str) -> None:
    target = f"{_POSIX_HOME}/.gemini/antigravity/brain/{bad_cid}/done.json"
    assert not guard._is_l1_own_brain_artifact_target(target, bad_cid)


def test_subprocess_isolation_canary() -> None:
    allow_payload = _make_l1_write_payload(
        f"{_POSIX_HOME}/.gemini/antigravity/brain/{_CALLER_CID.lower()}/done.json",
        cwd=str(_REPO_ROOT),
    )
    deny_payload = _make_l1_write_payload(
        "fractalpus/foo.py",
        cwd=str(_REPO_ROOT),
    )

    for payload, expect_allow in ((allow_payload, True), (deny_payload, False)):
        proc = subprocess.run(
            [sys.executable, "-I", "-S", "-B", str(_GUARD_SCRIPT)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            check=False,
            cwd=str(_REPO_ROOT),
        )
        assert proc.returncode == 0, f"stderr={proc.stderr!r}"
        parsed = json.loads(proc.stdout.strip() or "{}")
        assert _is_allowed(parsed) is expect_allow, f"payload={payload!r} resp={parsed!r}"
