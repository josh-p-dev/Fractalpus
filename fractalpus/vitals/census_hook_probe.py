# cli-only-intentional: reason=Wired into live_reality_census.py for on-demand fractalpus census CLI/CI (#9076) expiry=2027-07-01
"""Native-shell execution probe for repository ``hooks.json`` PreInvocation hooks."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_CHECK_ID = "hooks_native_shell_execution"
_CHECK_NAME = "Hooks native shell execution"
_EXCERPT_LIMIT = 240


def _excerpt(text: str, limit: int = _EXCERPT_LIMIT) -> str:
    """Return a whitespace-trimmed excerpt bounded to ``limit`` characters."""
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit]


def _coerce_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _make_check(
    status: str,
    detail: str,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": _CHECK_ID,
        "name": _CHECK_NAME,
        "status": status,
        "detail": detail,
        "evidence": evidence or {},
    }


def _extract_command_from_entries(entries: Any) -> str | None:
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        entry_type = entry.get("type")
        if entry_type is not None and entry_type != "command":
            continue
        raw_cmd = entry.get("command")
        if isinstance(raw_cmd, str) and raw_cmd.strip():
            return raw_cmd.strip()
    return None


def extract_pre_invocation_command(hooks_data: dict[str, Any]) -> str | None:
    """Extract the first enabled ``PreInvocation`` command from parsed ``hooks.json``.

    Supports both a top-level ``PreInvocation`` list and named hook sections such
    as ``{"fractalpus-pre-invocation": {"enabled": true, "PreInvocation": [...]}}``.
    Sections where ``enabled`` is explicitly ``False`` are skipped.
    """
    if not isinstance(hooks_data, dict):
        return None

    top_level = _extract_command_from_entries(hooks_data.get("PreInvocation"))
    if top_level is not None:
        return top_level

    for section in hooks_data.values():
        if not isinstance(section, dict):
            continue
        if section.get("enabled") is False:
            continue
        cmd = _extract_command_from_entries(section.get("PreInvocation"))
        if cmd is not None:
            return cmd

    return None


def run_native_shell_command(
    command: str,
    *,
    cwd: Path,
    stdin_payload: str = "{}",
    timeout_s: float = 10.0,
    is_windows: bool | None = None,
) -> dict[str, Any]:
    """Execute ``command`` via the OS native shell (``cmd.exe /c`` or ``sh -c``)."""
    use_windows = (os.name == "nt") if is_windows is None else bool(is_windows)
    shell = "cmd.exe" if use_windows else "sh"
    # On Windows, ``cmd.exe /s /c "<command>"`` preserves embedded quotes without
    # Python's list2cmdline escaping them as ``\"`` (which cmd.exe does not parse).
    run_target: str | list[str] = (
        f'{shell} /s /c "{command}"' if use_windows else [shell, "-c", command]
    )

    try:
        completed = subprocess.run(
            run_target,
            input=stdin_payload,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            cwd=str(cwd),
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "shell": shell,
            "exit_code": None,
            "stdout": _coerce_text(exc.stdout),
            "stderr": _coerce_text(exc.stderr),
            "timed_out": True,
            "error": f"command timed out after {timeout_s}s",
        }
    except OSError as exc:
        return {
            "shell": shell,
            "exit_code": None,
            "stdout": "",
            "stderr": "",
            "timed_out": False,
            "error": str(exc),
        }

    return {
        "shell": shell,
        "exit_code": completed.returncode,
        "stdout": completed.stdout or "",
        "stderr": completed.stderr or "",
        "timed_out": False,
        "error": None,
    }


def check_hooks_native_shell_execution(
    repo_root: Path | str,
    *,
    timeout_s: float = 10.0,
    stdin_payload: str = "{}",
) -> dict[str, Any]:
    """Verify ``hooks.json`` PreInvocation runs cleanly in the OS native shell."""
    root = Path(repo_root)
    hooks_path = root / "hooks.json"
    if not hooks_path.is_file():
        return _make_check(
            "unobserved",
            "hooks.json not found",
            {"path": "hooks.json"},
        )

    try:
        raw_text = hooks_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return _make_check(
            "fail",
            f"failed to read hooks.json: {exc}",
            {"path": "hooks.json"},
        )

    try:
        hooks_data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return _make_check(
            "fail",
            f"failed to parse hooks.json: {exc}",
            {"path": "hooks.json"},
        )

    if not isinstance(hooks_data, dict):
        return _make_check(
            "fail",
            "hooks.json root must be a JSON object",
            {"path": "hooks.json"},
        )

    command = extract_pre_invocation_command(hooks_data)
    if command is None:
        return _make_check(
            "fail",
            "no enabled PreInvocation command found in hooks.json",
            {"path": "hooks.json"},
        )

    result = run_native_shell_command(
        command,
        cwd=root,
        stdin_payload=stdin_payload,
        timeout_s=timeout_s,
    )
    shell = result["shell"]
    exit_code = result["exit_code"]
    stdout_text = result["stdout"]
    stderr_text = result["stderr"]
    timed_out = bool(result["timed_out"])
    error = result["error"]

    stdout_excerpt = _excerpt(stdout_text)
    stderr_excerpt = _excerpt(stderr_text)
    valid_json = False
    if stdout_text.strip():
        try:
            json.loads(stdout_text.strip())
            valid_json = True
        except json.JSONDecodeError:
            valid_json = False

    evidence: dict[str, Any] = {
        "path": "hooks.json",
        "shell": shell,
        "command": command,
        "exit_code": exit_code,
        "stdout_excerpt": stdout_excerpt,
        "stderr_excerpt": stderr_excerpt,
        "timed_out": timed_out,
        "valid_json": valid_json,
    }
    if error:
        evidence["error"] = error

    if timed_out:
        detail = f"hook timed out in {shell} (exit_code={exit_code}): {error}"
        if stderr_excerpt:
            detail = f"{detail}; stderr={stderr_excerpt!r}"
        return _make_check("fail", detail, evidence)

    if error:
        return _make_check(
            "fail",
            f"failed to launch hook in {shell} (exit_code={exit_code}): {error}",
            evidence,
        )

    if exit_code != 0:
        parts = [f"hook failed in {shell} with exit_code={exit_code}"]
        if stderr_excerpt:
            parts.append(f"stderr={stderr_excerpt!r}")
        if stdout_excerpt:
            parts.append(f"stdout={stdout_excerpt!r}")
        return _make_check("fail", "; ".join(parts), evidence)

    if not stdout_text.strip():
        detail = f"hook returned empty stdout in {shell} (exit_code={exit_code})"
        if stderr_excerpt:
            detail = f"{detail}; stderr={stderr_excerpt!r}"
        return _make_check("fail", detail, evidence)

    if not valid_json:
        parts = [
            f"hook stdout is not valid JSON in {shell} (exit_code={exit_code})",
            f"stdout={stdout_excerpt!r}",
        ]
        if stderr_excerpt:
            parts.append(f"stderr={stderr_excerpt!r}")
        return _make_check("fail", "; ".join(parts), evidence)

    return _make_check(
        "pass",
        f"hook succeeded in {shell} (exit_code=0, valid_json=True)",
        evidence,
    )


__all__ = [
    "check_hooks_native_shell_execution",
    "extract_pre_invocation_command",
    "run_native_shell_command",
]
