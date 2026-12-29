"""Fail-closed launcher for target-project Pinned L0 conversations."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable


def _extract_conversation_id(payload: Any) -> str | None:
    """Extract a conversation ID from a parsed JSON receipt if present."""
    if not isinstance(payload, dict):
        return None
    for key in ("conversation_id", "conversationId", "cid"):
        value = payload.get(key)
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                return stripped
    return None


def _parse_stdout_json(stdout: str) -> dict[str, Any] | None:
    """Parse JSON receipt from stdout (whole output first, then trailing JSON lines)."""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except (ValueError, TypeError):
        pass
    for line in reversed(text.splitlines()):
        cand = line.strip()
        if not cand or not cand.startswith("{"):
            continue
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                return parsed
        except (ValueError, TypeError):
            continue
    return None


def launch_project_l0(
    project_id: str,
    repo_path: str | Path,
    brief_file: str | Path,
    *,
    slot: str | None = None,
    title: str | None = None,
    epic: int | None = None,
    issue: int | None = None,
    model: str | None = None,
    extra_args: list[str] | None = None,
    dry_run: bool = False,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Launch a pinned L0 conversation in the specified Antigravity project.

    Validates inputs fail-closed, constructs the exact ``fractalpus bus launch-one``
    command, and parses a JSON receipt from stdout when available.
    """
    norm_project_id = project_id.strip() if isinstance(project_id, str) else ""
    if not norm_project_id:
        return {
            "ok": False,
            "error": "invalid_project_id",
            "project_id": norm_project_id,
            "repo_path": str(repo_path),
            "brief_file": str(brief_file),
            "command": [],
            "returncode": None,
            "conversation_id": None,
            "stdout": "",
            "stderr": "",
            "dry_run": bool(dry_run),
        }

    repo_p = Path(repo_path)
    if not repo_p.exists() or not repo_p.is_dir():
        return {
            "ok": False,
            "error": "repo_path_not_found",
            "project_id": norm_project_id,
            "repo_path": str(repo_path),
            "brief_file": str(brief_file),
            "command": [],
            "returncode": None,
            "conversation_id": None,
            "stdout": "",
            "stderr": "",
            "dry_run": bool(dry_run),
        }

    brief_p = Path(brief_file)
    if not brief_p.exists() or not brief_p.is_file():
        return {
            "ok": False,
            "error": "brief_file_not_found",
            "project_id": norm_project_id,
            "repo_path": str(repo_p.resolve()),
            "brief_file": str(brief_file),
            "command": [],
            "returncode": None,
            "conversation_id": None,
            "stdout": "",
            "stderr": "",
            "dry_run": bool(dry_run),
        }

    resolved_repo = repo_p.resolve()
    resolved_brief = brief_p.resolve()

    cmd: list[str] = [
        sys.executable,
        "-m",
        "fractalpus",
        "bus",
        "launch-one",
        "--level",
        "L0",
        "--project-id",
        norm_project_id,
        "--repo-root",
        str(resolved_repo),
        "--brief-file",
        str(resolved_brief),
    ]
    if slot is not None and str(slot).strip():
        cmd.extend(["--slot", str(slot).strip()])
    if title is not None and str(title).strip():
        cmd.extend(["--title", str(title).strip()])
    if epic is not None:
        cmd.extend(["--epic", str(epic)])
    if issue is not None:
        cmd.extend(["--issue", str(issue)])
    if model is not None and str(model).strip():
        cmd.extend(["--model", str(model).strip()])
    if extra_args:
        cmd.extend(str(arg) for arg in extra_args)

    if dry_run:
        return {
            "ok": True,
            "returncode": 0,
            "command": cmd,
            "project_id": norm_project_id,
            "repo_path": str(resolved_repo),
            "brief_file": str(resolved_brief),
            "conversation_id": None,
            "stdout": "",
            "stderr": "",
            "dry_run": True,
        }

    exec_fn = runner if runner is not None else subprocess.run
    proc = exec_fn(cmd, capture_output=True, text=True, check=False)
    returncode = int(getattr(proc, "returncode", 1))
    stdout = str(getattr(proc, "stdout", "") or "")
    stderr = str(getattr(proc, "stderr", "") or "")
    parsed = _parse_stdout_json(stdout)
    conv_id = _extract_conversation_id(parsed)

    return {
        "ok": returncode == 0,
        "returncode": returncode,
        "command": cmd,
        "project_id": norm_project_id,
        "repo_path": str(resolved_repo),
        "brief_file": str(resolved_brief),
        "conversation_id": conv_id,
        "stdout": stdout,
        "stderr": stderr,
        "dry_run": False,
    }


__all__ = ["launch_project_l0"]
