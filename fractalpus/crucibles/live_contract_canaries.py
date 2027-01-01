"""Tier 1 Live Contract Canaries (<5s wall time, zero Windows console popups).

Runnable via:
    python -m fractalpus.crucibles.live_contract_canaries --json [--repo PATH] [--timeout SECONDS]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

_ALLOWED_PRE_INVOCATION_KEYS = frozenset({"injectSteps"})
_AT_PROMPT_RE = re.compile(r"@prompt:([A-Za-z0-9_.\-/]*)")
_SLASH_CMD_LINK_RE = re.compile(r"\[([^\]]*)\]\(slashCommand;([^)]*)\)")


def windows_silent_subprocess_kwargs() -> dict[str, Any]:
    """Return kwargs that suppress console windows on Windows."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {"creationflags": 0}


def validate_pre_invocation_hook_result(payload: Any) -> tuple[bool, list[str]]:
    """Validate Antigravity PreInvocationHookResult protojson schema.

    Rules:
    - Payload must be a dict.
    - Top-level key allowlist: ONLY {"injectSteps"} (empty {} is valid).
    - If injectSteps is present, it must be a list of dicts where each item has
      systemMessage (dict) -> metadata (dict) -> user_markdown (str).
    """
    errors: list[str] = []
    if not isinstance(payload, dict):
        return False, [f"expected dict, got {type(payload).__name__}"]

    unknown_keys = sorted(k for k in payload if k not in _ALLOWED_PRE_INVOCATION_KEYS)
    if unknown_keys:
        errors.append(
            f"unknown top-level key(s) in PreInvocationHookResult: {', '.join(unknown_keys)}"
        )

    if "injectSteps" in payload:
        steps = payload["injectSteps"]
        if not isinstance(steps, list):
            errors.append(f"injectSteps must be a list, got {type(steps).__name__}")
        else:
            for idx, item in enumerate(steps):
                if not isinstance(item, dict):
                    errors.append(
                        f"injectSteps[{idx}] must be a dict, got {type(item).__name__}"
                    )
                    continue
                sys_msg = item.get("systemMessage")
                if not isinstance(sys_msg, dict):
                    errors.append(
                        f"injectSteps[{idx}].systemMessage must be a dict, "
                        f"got {type(sys_msg).__name__}"
                    )
                    continue
                metadata = sys_msg.get("metadata")
                if not isinstance(metadata, dict):
                    errors.append(
                        f"injectSteps[{idx}].systemMessage.metadata must be a dict, "
                        f"got {type(metadata).__name__}"
                    )
                    continue
                user_md = metadata.get("user_markdown")
                if not isinstance(user_md, str):
                    errors.append(
                        f"injectSteps[{idx}].systemMessage.metadata.user_markdown must be a str, "
                        f"got {type(user_md).__name__}"
                    )

    return len(errors) == 0, errors


def _extract_primary_command(command: str) -> str:
    """Extract the first shell command segment before '||' if shell-chained."""
    return command.split("||", 1)[0].strip()


def _extract_python_c_code(command: str) -> str | None:
    """Extract the code string from `python -B -c "..."` if present."""
    primary = _extract_primary_command(command)
    match = re.match(r'^python(?:3)?\s+(?:-[A-Za-z]+\s+)*-c\s+"(.*)"$', primary, re.DOTALL)
    if not match:
        return None
    raw = match.group(1)
    # Undo double-quote escaping from hooks.json shell command string.
    return raw.replace('\\"', '"').replace("\\\\", "\\")


def _run_hook_command(
    command: str,
    stdin_payload: dict[str, Any],
    *,
    cwd: Path,
    timeout_s: float,
    disable_native: bool = False,
) -> tuple[subprocess.CompletedProcess[str] | None, str | None]:
    """Run a hooks.json command string with JSON stdin and no Windows console popup."""
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    env["FRACTALPUS_DISABLE_HOOK_DAEMON"] = "1"
    if disable_native:
        env["FRACTALPUS_DISABLE_NATIVE_HOOKS"] = "1"
    else:
        env.pop("FRACTALPUS_DISABLE_NATIVE_HOOKS", None)

    stdin_text = json.dumps(stdin_payload)
    code = _extract_python_c_code(command)
    if code is not None:
        args: list[str] = [sys.executable, "-B", "-c", code]
    else:
        primary = _extract_primary_command(command)
        args = [primary]

    try:
        proc = subprocess.run(
            args,
            input=stdin_text,
            check=False,
            text=True,
            capture_output=True,
            cwd=str(cwd),
            env=env,
            timeout=timeout_s,
            shell=(code is None),
            **windows_silent_subprocess_kwargs(),
        )
        return proc, None
    except subprocess.TimeoutExpired:
        return None, f"timeout after {timeout_s:.2f}s"
    except OSError as exc:
        return None, f"os error: {exc}"


def _find_hook_command(hooks_data: dict[str, Any], event_name: str, matcher: str | None = None) -> str | None:
    """Locate a hook command string inside hooks.json."""
    for entry in hooks_data.values():
        if not isinstance(entry, dict) or not entry.get("enabled", True):
            continue
        items = entry.get(event_name)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            if matcher is not None:
                if item.get("matcher") != matcher:
                    continue
                sub_hooks = item.get("hooks")
                if isinstance(sub_hooks, list):
                    for sub in sub_hooks:
                        if isinstance(sub, dict) and isinstance(sub.get("command"), str):
                            return sub["command"]
            else:
                if isinstance(item.get("command"), str):
                    return item["command"]
    return None


def _parse_json_output(stdout: str) -> tuple[Any | None, str | None]:
    stripped = stdout.strip()
    if not stripped:
        return None, "empty stdout"
    try:
        return json.loads(stripped), None
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON: {exc}"


def _load_hooks_parity_context(
    repo_root: Path,
    timeout_s: float,
) -> tuple[
    dict[str, Any] | None,
    list[tuple[str, str, dict[str, Any], bool, bool]],
    list[str],
    dict[str, Any],
]:
    """Load hooks.json and build the 4 flat parity subtasks."""
    hooks_path = repo_root / "hooks.json"
    if not hooks_path.is_file():
        return (
            {
                "id": "hooks_json_pre_invocation_parity",
                "ok": False,
                "detail": f"missing hooks.json at {hooks_path}",
                "receipt": {"hooks_json_exists": False},
            },
            [],
            [],
            {},
        )

    try:
        hooks_data = json.loads(hooks_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return (
            {
                "id": "hooks_json_pre_invocation_parity",
                "ok": False,
                "detail": f"failed to parse hooks.json: {exc}",
                "receipt": {"hooks_json_valid": False},
            },
            [],
            [],
            {},
        )

    pre_inv_cmd = _find_hook_command(hooks_data, "PreInvocation")
    pre_tool_cmd = _find_hook_command(hooks_data, "PreToolUse", matcher="run_command")
    errors: list[str] = []
    receipt: dict[str, Any] = {
        "pre_invocation_found": pre_inv_cmd is not None,
        "pre_tool_use_found": pre_tool_cmd is not None,
    }

    if not pre_inv_cmd:
        errors.append("PreInvocation command not found in hooks.json")
    if not pre_tool_cmd:
        errors.append("PreToolUse run_command command not found in hooks.json")

    pre_inv_payload = {
        "lastUserInput": "check status",
        "invocationNum": 2,
        "cwd": str(repo_root),
        "workspacePaths": [str(repo_root)],
    }
    pre_tool_payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "run_command",
        "tool_input": {"CommandLine": "git status"},
        "cwd": str(repo_root),
    }

    subtasks: list[tuple[str, str, dict[str, Any], bool, bool]] = []
    if pre_inv_cmd:
        subtasks.append(("pre_invocation_native_default", pre_inv_cmd, pre_inv_payload, False, True))
        subtasks.append(("pre_invocation_python_parity", pre_inv_cmd, pre_inv_payload, True, True))
    if pre_tool_cmd:
        subtasks.append(("pre_tool_use_native_default", pre_tool_cmd, pre_tool_payload, False, False))
        subtasks.append(("pre_tool_use_python_parity", pre_tool_cmd, pre_tool_payload, True, False))

    return None, subtasks, errors, receipt


def _run_one_hook_parity_subtask(
    repo_root: Path,
    timeout_s: float,
    label: str,
    cmd: str,
    payload: dict[str, Any],
    disable_native: bool,
    *,
    validate_pre_inv: bool,
) -> tuple[str, dict[str, Any], str | None]:
    proc, err = _run_hook_command(
        cmd,
        payload,
        cwd=repo_root,
        timeout_s=max(0.5, float(timeout_s)),
        disable_native=disable_native,
    )
    if err or proc is None:
        return label, {"ok": False, "error": err}, f"{label} failed: {err}"
    if proc.returncode != 0:
        return (
            label,
            {"ok": False, "returncode": proc.returncode, "stderr": proc.stderr[:200]},
            f"{label} exit={proc.returncode}",
        )
    parsed, parse_err = _parse_json_output(proc.stdout)
    if parse_err is not None:
        return label, {"ok": False, "error": parse_err}, f"{label} {parse_err}"
    if validate_pre_inv:
        valid, schema_errs = validate_pre_invocation_hook_result(parsed)
        return (
            label,
            {
                "ok": valid,
                "returncode": proc.returncode,
                "keys": sorted(parsed.keys()) if isinstance(parsed, dict) else None,
            },
            None if valid else f"{label} schema invalid: {'; '.join(schema_errs)}",
        )
    if not isinstance(parsed, dict):
        return (
            label,
            {"ok": False, "error": f"expected dict, got {type(parsed).__name__}"},
            f"{label} invalid output: {type(parsed).__name__}",
        )
    return (
        label,
        {"ok": True, "returncode": proc.returncode, "keys": sorted(parsed.keys())},
        None,
    )


def _check_hooks_json_pre_invocation_parity(repo_root: Path, timeout_s: float) -> dict[str, Any]:
    t0 = time.perf_counter()
    check_id = "hooks_json_pre_invocation_parity"
    early_error, subtasks, errors, receipt = _load_hooks_parity_context(repo_root, timeout_s)
    if early_error is not None:
        early_error["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        return early_error

    for lbl, cmd, pl, dis, vpi in subtasks:
        lbl_out, entry, err_msg = _run_one_hook_parity_subtask(
            repo_root,
            timeout_s,
            lbl,
            cmd,
            pl,
            dis,
            validate_pre_inv=vpi,
        )
        receipt[lbl_out] = entry
        if err_msg:
            errors.append(err_msg)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "id": check_id,
        "ok": len(errors) == 0,
        "elapsed_ms": elapsed_ms,
        "detail": "ok" if not errors else "; ".join(errors),
        "receipt": receipt,
    }


def _check_invocation_num_1_debounce(repo_root: Path, timeout_s: float) -> dict[str, Any]:
    t0 = time.perf_counter()
    check_id = "invocation_num_1_debounce"
    hooks_path = repo_root / "hooks.json"
    if not hooks_path.is_file():
        return {
            "id": check_id,
            "ok": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "detail": f"missing hooks.json at {hooks_path}",
            "receipt": {},
        }

    try:
        hooks_data = json.loads(hooks_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {
            "id": check_id,
            "ok": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "detail": f"failed to parse hooks.json: {exc}",
            "receipt": {},
        }

    pre_inv_cmd = _find_hook_command(hooks_data, "PreInvocation")
    if not pre_inv_cmd:
        return {
            "id": check_id,
            "ok": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "detail": "PreInvocation command not found in hooks.json",
            "receipt": {},
        }

    payload = {
        "lastUserInput": "hello",
        "invocationNum": 1,
        "cwd": str(repo_root),
        "workspacePaths": [str(repo_root)],
    }
    proc, err = _run_hook_command(
        pre_inv_cmd,
        payload,
        cwd=repo_root,
        timeout_s=max(0.5, float(timeout_s)),
        disable_native=True,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    if err or proc is None:
        return {
            "id": check_id,
            "ok": False,
            "elapsed_ms": elapsed_ms,
            "detail": f"PreInvocation invocationNum=1 failed: {err}",
            "receipt": {"error": err},
        }
    if proc.returncode != 0:
        return {
            "id": check_id,
            "ok": False,
            "elapsed_ms": elapsed_ms,
            "detail": f"PreInvocation invocationNum=1 exit={proc.returncode}",
            "receipt": {"returncode": proc.returncode, "stderr": proc.stderr[:200]},
        }
    parsed, parse_err = _parse_json_output(proc.stdout)
    if parse_err is not None:
        return {
            "id": check_id,
            "ok": False,
            "elapsed_ms": elapsed_ms,
            "detail": f"PreInvocation invocationNum=1 {parse_err}",
            "receipt": {"returncode": proc.returncode},
        }
    valid, schema_errs = validate_pre_invocation_hook_result(parsed)
    return {
        "id": check_id,
        "ok": valid,
        "elapsed_ms": elapsed_ms,
        "detail": "ok" if valid else "; ".join(schema_errs),
        "receipt": {
            "returncode": proc.returncode,
            "keys": sorted(parsed.keys()) if isinstance(parsed, dict) else None,
            "schema_valid": valid,
        },
    }


def _check_readme_copy_paste_prompts(repo_root: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    check_id = "readme_copy_paste_prompts"
    readme_path = repo_root / "README.md"
    if not readme_path.is_file():
        return {
            "id": check_id,
            "ok": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "detail": f"missing README.md at {readme_path}",
            "receipt": {},
        }

    text = readme_path.read_text(encoding="utf-8")
    issues: list[str] = []

    slash_matches = list(_SLASH_CMD_LINK_RE.finditer(text))
    for match in slash_matches:
        label, cmd = match.group(1), match.group(2)
        if not label.strip() or not cmd.strip():
            issues.append(f"empty slashCommand link: {match.group(0)!r}")
        elif any(ch.isspace() for ch in cmd):
            issues.append(f"whitespace in slashCommand target: {match.group(0)!r}")

    prompt_matches = list(_AT_PROMPT_RE.finditer(text))
    for match in prompt_matches:
        name = match.group(1)
        if not name:
            issues.append("malformed @prompt: with empty name")

    # Detect dangling "@prompt:" followed immediately by whitespace or invalid symbol.
    for match in re.finditer(r"@prompt:([^\s`)\],;]*)", text):
        name = match.group(1)
        if not name or not re.fullmatch(r"[A-Za-z0-9_.\-/]+", name):
            issues.append(f"invalid @prompt: token {match.group(0)!r}")

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "id": check_id,
        "ok": len(issues) == 0,
        "elapsed_ms": elapsed_ms,
        "detail": "ok" if not issues else "; ".join(issues[:5]),
        "receipt": {
            "slash_command_links": len(slash_matches),
            "prompt_refs": len(prompt_matches),
            "issue_count": len(issues),
        },
    }


def _check_multi_seat_real_computer_crucible() -> dict[str, Any]:
    """Run the fast pure-stdlib Gen-2 multi-seat real-computer crucible canary."""
    t0 = time.perf_counter()
    check_id = "multi_seat_real_computer_crucible"
    try:
        from fractalpus.crucibles.multi_seat_real_computer_crucible import (
            run_multi_seat_canary,
        )

        result = run_multi_seat_canary()
        if not isinstance(result, dict):
            return {
                "id": check_id,
                "ok": False,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "detail": f"expected dict, got {type(result).__name__}",
                "receipt": {},
            }
        result.setdefault("id", check_id)
        result.setdefault("elapsed_ms", round((time.perf_counter() - t0) * 1000.0, 2))
        return result
    except Exception as exc:  # noqa: BLE001
        return {
            "id": check_id,
            "ok": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "detail": f"canary raised exception: {exc}",
            "receipt": {},
        }


def _check_cli_contract_health(repo_root: Path, timeout_s: float) -> dict[str, Any]:
    t0 = time.perf_counter()
    check_id = "cli_contract_health"
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    cmd = [sys.executable, "-B", "-m", "fractalpus.cli", "--help"]
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            cwd=str(repo_root),
            env=env,
            timeout=max(0.5, float(timeout_s)),
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return {
            "id": check_id,
            "ok": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "detail": f"cli --help timed out after {timeout_s:.2f}s",
            "receipt": {"command": cmd},
        }
    except OSError as exc:
        return {
            "id": check_id,
            "ok": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "detail": f"cli --help os error: {exc}",
            "receipt": {"command": cmd},
        }

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    has_output = bool(proc.stdout.strip())
    ok = proc.returncode == 0 and has_output
    detail = "ok"
    if proc.returncode != 0:
        detail = f"exit={proc.returncode}"
    elif not has_output:
        detail = "empty stdout"

    return {
        "id": check_id,
        "ok": ok,
        "elapsed_ms": elapsed_ms,
        "detail": detail,
        "receipt": {
            "command": cmd,
            "returncode": proc.returncode,
            "stdout_bytes": len(proc.stdout),
        },
    }


def _run_python_parity_batch(
    repo_root: Path,
    timeout_s: float,
    pre_inv_payload: dict[str, Any],
    inv1_payload: dict[str, Any],
    pre_tool_payload: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Run all 3 Python-parity hook dispatches in one warm Python subprocess.

    Eliminates 2 redundant cold Windows Python/Defender boots while preserving
    exact schema validation and the <5000ms Tier-1 wall-time budget.
    """
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    env["FRACTALPUS_DISABLE_HOOK_DAEMON"] = "1"
    env["FRACTALPUS_DISABLE_NATIVE_HOOKS"] = "1"
    env["PYTHONPATH"] = str(repo_root)

    script = (
        "import json, sys\n"
        "from concurrent.futures import ThreadPoolExecutor\n"
        "from hooks import pre_invocation_dispatcher as pid, pre_tool_use_dispatcher as ptd\n"
        "for _mod in ('_hook_envelope', 'pcp_recovery_hook', 'shift_staleness_guard', 'fractal_topology_guard'):\n"
        "  try:\n"
        "    __import__(f'hooks.{_mod}')\n"
        "  except Exception:\n"
        "    pass\n"
        "batch = json.loads(sys.stdin.read())\n"
        "jobs = [\n"
        "  ('pre_invocation_python_parity', lambda: pid.dispatch_pre_invocation(batch['pre_inv'], allow_native=False)),\n"
        "  ('invocation_num_1_debounce', lambda: pid.dispatch_pre_invocation(batch['inv1'], allow_native=False)),\n"
        "  ('pre_tool_use_python_parity', lambda: ptd.dispatch_pre_tool_use(batch['pre_tool'], allow_native=False)),\n"
        "]\n"
        "with ThreadPoolExecutor(max_workers=len(jobs)) as ex:\n"
        "  futs = [(k, ex.submit(fn)) for k, fn in jobs]\n"
        "  out = {k: fut.result() for k, fut in futs}\n"
        "print(json.dumps(out))\n"
    )
    stdin_text = json.dumps(
        {
            "pre_inv": pre_inv_payload,
            "inv1": inv1_payload,
            "pre_tool": pre_tool_payload,
        }
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-B", "-c", script],
            input=stdin_text,
            check=False,
            text=True,
            capture_output=True,
            cwd=str(repo_root),
            env=env,
            timeout=max(0.5, float(timeout_s)),
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return None, f"timeout after {timeout_s:.2f}s"
    except OSError as exc:
        return None, f"os error: {exc}"
    if proc.returncode != 0:
        return None, f"exit={proc.returncode}: {proc.stderr[:200]}"
    parsed, parse_err = _parse_json_output(proc.stdout)
    if parse_err is not None or not isinstance(parsed, dict):
        return None, parse_err or f"expected dict, got {type(parsed).__name__}"
    return parsed, None


def _resolve_effective_timeout_s(timeout_s: float | None = None) -> float:
    """Resolve effective per-check timeout with Windows/CPU-load awareness."""
    if timeout_s is not None:
        return max(0.5, float(timeout_s))

    env_raw = os.environ.get("FRACTALPUS_CANARY_TIMEOUT_S", "").strip()
    if env_raw:
        try:
            env_val = float(env_raw)
        except ValueError:
            env_val = 0.0
        if env_val > 0.0:
            return max(0.5, env_val)

    base = 15.0 if os.name == "nt" else 10.0
    try:
        load1 = float(os.getloadavg()[0])
    except (AttributeError, OSError):
        return base
    cpus = max(1, os.cpu_count() or 1)
    if load1 > cpus:
        return base * (load1 / cpus)
    return base


def run_live_contract_canaries(
    repo_root: Path | str | None = None,
    *,
    timeout_s: float | None = None,
    timeout_seconds: float | None = None,
    include_cli: bool = True,
) -> dict[str, Any]:
    """Run Tier 1 Live Contract Canaries concurrently in a single flat pool."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    requested_timeout = timeout_s if timeout_s is not None else timeout_seconds
    effective_timeout_s = _resolve_effective_timeout_s(requested_timeout)
    fut_timeout = max(effective_timeout_s + 2.0, 2.0)

    parity_t0 = time.perf_counter()
    early_error, parity_subtasks, parity_errors, parity_receipt = _load_hooks_parity_context(
        root, effective_timeout_s
    )

    native_subtasks = [s for s in parity_subtasks if not s[3]]
    py_subtasks = [s for s in parity_subtasks if s[3]]
    use_warm_py_batch = len(py_subtasks) == 2

    pre_inv_payload = {
        "lastUserInput": "check status",
        "invocationNum": 2,
        "cwd": str(root),
        "workspacePaths": [str(root)],
    }
    inv1_payload = {
        "lastUserInput": "hello",
        "invocationNum": 1,
        "cwd": str(root),
        "workspacePaths": [str(root)],
    }
    pre_tool_payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "run_command",
        "tool_input": {"CommandLine": "git status"},
        "cwd": str(root),
    }

    tasks: list[tuple[str, Any]] = [
        ("readme_copy_paste_prompts", lambda: _check_readme_copy_paste_prompts(root)),
        ("multi_seat_real_computer_crucible", _check_multi_seat_real_computer_crucible),
    ]
    if not use_warm_py_batch:
        tasks.append(
            (
                "invocation_num_1_debounce",
                lambda: _check_invocation_num_1_debounce(root, effective_timeout_s),
            )
        )
    if include_cli:
        tasks.append(
            ("cli_contract_health", lambda: _check_cli_contract_health(root, effective_timeout_s))
        )

    active_subtasks = native_subtasks if use_warm_py_batch else parity_subtasks
    total_workers = max(1, len(active_subtasks) + len(tasks) + (1 if use_warm_py_batch else 0))
    checks: list[dict[str, Any]] = []
    pool = ThreadPoolExecutor(max_workers=total_workers)
    try:
        parity_futures = [
            (
                lbl,
                pool.submit(
                    _run_one_hook_parity_subtask,
                    root,
                    effective_timeout_s,
                    lbl,
                    cmd,
                    pl,
                    dis,
                    validate_pre_inv=vpi,
                ),
            )
            for lbl, cmd, pl, dis, vpi in active_subtasks
        ]
        py_batch_fut = (
            pool.submit(
                _run_python_parity_batch,
                root,
                effective_timeout_s,
                pre_inv_payload,
                inv1_payload,
                pre_tool_payload,
            )
            if use_warm_py_batch
            else None
        )
        futures = [(cid, pool.submit(fn)) for cid, fn in tasks]

        if early_error is not None:
            early_error["elapsed_ms"] = round((time.perf_counter() - parity_t0) * 1000.0, 2)
            checks.append(early_error)
        else:
            for lbl, fut in parity_futures:
                try:
                    lbl_out, entry, err_msg = fut.result(timeout=fut_timeout)
                    parity_receipt[lbl_out] = entry
                    if err_msg:
                        parity_errors.append(err_msg)
                except Exception as exc:  # noqa: BLE001
                    parity_receipt[lbl] = {"ok": False, "error": f"canary raised exception: {exc}"}
                    parity_errors.append(f"{lbl} raised exception: {exc}")

            if py_batch_fut is not None:
                batch_t0 = time.perf_counter()
                try:
                    batch_out, batch_err = py_batch_fut.result(timeout=fut_timeout)
                except Exception as exc:  # noqa: BLE001
                    batch_out, batch_err = None, f"canary raised exception: {exc}"
                batch_ms = round((time.perf_counter() - batch_t0) * 1000.0, 2)

                if batch_err or batch_out is None:
                    for lbl in ("pre_invocation_python_parity", "pre_tool_use_python_parity"):
                        parity_receipt[lbl] = {"ok": False, "error": batch_err}
                        parity_errors.append(f"{lbl} failed: {batch_err}")
                    checks.append(
                        {
                            "id": "invocation_num_1_debounce",
                            "ok": False,
                            "elapsed_ms": batch_ms,
                            "detail": f"PreInvocation invocationNum=1 failed: {batch_err}",
                            "receipt": {"error": batch_err},
                        }
                    )
                else:
                    pi_res = batch_out.get("pre_invocation_python_parity")
                    pi_ok, pi_errs = validate_pre_invocation_hook_result(pi_res)
                    parity_receipt["pre_invocation_python_parity"] = {
                        "ok": pi_ok,
                        "returncode": 0,
                        "keys": sorted(pi_res.keys()) if isinstance(pi_res, dict) else None,
                    }
                    if not pi_ok:
                        parity_errors.append(
                            f"pre_invocation_python_parity schema invalid: {'; '.join(pi_errs)}"
                        )

                    pt_res = batch_out.get("pre_tool_use_python_parity")
                    pt_ok = isinstance(pt_res, dict)
                    parity_receipt["pre_tool_use_python_parity"] = {
                        "ok": pt_ok,
                        "returncode": 0,
                        "keys": sorted(pt_res.keys()) if pt_ok else None,
                    }
                    if not pt_ok:
                        parity_errors.append(
                            f"pre_tool_use_python_parity invalid output: {type(pt_res).__name__}"
                        )

                    inv1_res = batch_out.get("invocation_num_1_debounce")
                    inv1_ok, inv1_errs = validate_pre_invocation_hook_result(inv1_res)
                    checks.append(
                        {
                            "id": "invocation_num_1_debounce",
                            "ok": inv1_ok,
                            "elapsed_ms": batch_ms,
                            "detail": "ok" if inv1_ok else "; ".join(inv1_errs),
                            "receipt": {
                                "returncode": 0,
                                "keys": sorted(inv1_res.keys()) if isinstance(inv1_res, dict) else None,
                                "schema_valid": inv1_ok,
                            },
                        }
                    )

            checks.append(
                {
                    "id": "hooks_json_pre_invocation_parity",
                    "ok": len(parity_errors) == 0,
                    "elapsed_ms": round((time.perf_counter() - parity_t0) * 1000.0, 2),
                    "detail": "ok" if not parity_errors else "; ".join(parity_errors),
                    "receipt": parity_receipt,
                }
            )

        for cid, fut in futures:
            try:
                checks.append(fut.result(timeout=fut_timeout))
            except Exception as exc:  # noqa: BLE001
                checks.append(
                    {
                        "id": cid,
                        "ok": False,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                        "detail": f"canary raised exception: {exc}",
                        "receipt": {},
                    }
                )
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "ok": all(bool(c.get("ok")) for c in checks),
        "elapsed_ms": elapsed_ms,
        "effective_timeout_s": effective_timeout_s,
        "checks": checks,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run Tier 1 Live Contract Canaries.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    parser.add_argument("--repo", default=None, help="Repository root path (default: cwd).")
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Per-check timeout in seconds (default: adaptive).",
    )
    parser.add_argument("--no-cli", action="store_true", help="Skip CLI contract health check.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    result = run_live_contract_canaries(
        args.repo,
        timeout_s=args.timeout,
        include_cli=not args.no_cli,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        status = "PASS" if result["ok"] else "FAIL"
        print(f"Tier 1 Live Contract Canaries: {status} ({result['elapsed_ms']}ms)")
        for check in result["checks"]:
            mark = "PASS" if check["ok"] else "FAIL"
            print(f"  [{mark}] {check['id']} ({check['elapsed_ms']}ms): {check['detail']}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
