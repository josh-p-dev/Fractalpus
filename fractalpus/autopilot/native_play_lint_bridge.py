"""Native Pure-Blood S0 multi-repo playbook lint bridge with Python fallback.

Discovers the compiled ``play_lint_s0`` native binary when available and falls
back honestly to a deterministic pure-stdlib Python implementation with exact
contract parity when absent, disabled, or failing.

All subprocess calls use ``windows_silent_subprocess_kwargs()`` so Windows hosts
never flash console windows. Zero invented caps.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_ENV_BIN_VAR = "FRACTALPUS_PLAY_LINT_S0_BIN"
_ENV_DISABLE_VAR = "FRACTALPUS_PLAY_LINT_S0_DISABLE"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_DEFAULT_SUBPROCESS_TIMEOUT_S = 15.0

_VALID_PLAYBOOK_KINDS: frozenset[str] = frozenset(
    {
        "pr_triage",
        "ci_recovery",
        "upgrade_convergence",
        "stale_lock_healing",
    }
)


def _env_disabled() -> bool:
    return os.environ.get(_ENV_DISABLE_VAR, "").strip().lower() in _TRUTHY_ENV_VALUES


def _has_whitespace(value: str) -> bool:
    return any(ch in (" ", "\t", "\n", "\r") for ch in value)


def _str_field(data: Mapping[str, Any], key: str) -> str:
    val = data.get(key)
    return val if isinstance(val, str) else ""


def resolve_play_lint_s0_binary(
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Locate the compiled ``play_lint_s0`` native binary if available."""
    if binary_path is not None:
        explicit = Path(binary_path)
        return explicit if explicit.is_file() else None

    env_override = os.environ.get(_ENV_BIN_VAR, "").strip()
    if env_override:
        candidate = Path(env_override)
        return candidate if candidate.is_file() else None

    exe_names = (
        ("play_lint_s0.exe", "play_lint_s0")
        if sys.platform == "win32"
        else ("play_lint_s0", "play_lint_s0.exe")
    )
    rel_dirs = (
        Path("fractalpus-native") / "play_lint_s0" / "target" / "release",
        Path("fractalpus-native") / "play_lint_s0" / "build",
        Path("fractalpus-native") / "play_lint_s0" / "target",
        Path("fractalpus-native") / "play_lint_s0",
    )

    search_roots: list[Path] = []
    if repo_root is not None:
        search_roots.append(Path(repo_root).resolve())
    else:
        here = Path(__file__).resolve()
        if len(here.parents) >= 3:
            search_roots.append(here.parents[2])
        cwd = Path.cwd().resolve()
        if cwd not in search_roots:
            search_roots.append(cwd)

    for root in search_roots:
        for rel_dir in rel_dirs:
            for name in exe_names:
                cand = root / rel_dir / name
                if cand.is_file():
                    return cand
    return None


def _invoke_native(binary: Path, payload: dict[str, Any]) -> dict[str, Any] | None:
    request_json = json.dumps(payload, ensure_ascii=False)
    try:
        proc = subprocess.run(
            [str(binary)],
            input=request_json,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=_DEFAULT_SUBPROCESS_TIMEOUT_S,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        parsed = json.loads(proc.stdout.strip().splitlines()[-1])
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict) or not parsed.get("ok"):
        return None
    return parsed


def _normalize_playbook_payload(playbook: Mapping[str, Any]) -> dict[str, Any]:
    raw_repos = playbook.get("repos")
    repos = [str(r) for r in raw_repos] if isinstance(raw_repos, list) else []
    raw_steps = playbook.get("steps")
    steps: list[dict[str, Any]] = []
    if isinstance(raw_steps, list):
        for item in raw_steps:
            if not isinstance(item, Mapping):
                continue
            raw_deps = item.get("depends_on")
            deps = [str(d) for d in raw_deps] if isinstance(raw_deps, list) else []
            steps.append(
                {
                    "id": _str_field(item, "id"),
                    "playbook": _str_field(item, "playbook"),
                    "repo": _str_field(item, "repo"),
                    "branch": _str_field(item, "branch"),
                    "gate": _str_field(item, "gate"),
                    "depends_on": deps,
                }
            )
    return {
        "name": _str_field(playbook, "name"),
        "version": _str_field(playbook, "version"),
        "repos": repos,
        "steps": steps,
    }


def _lint_playbook_python(playbook: Mapping[str, Any]) -> dict[str, Any]:
    pb = _normalize_playbook_payload(playbook)
    errors: list[str] = []

    name = pb["name"]
    if not name:
        errors.append("missing playbook name")
    elif _has_whitespace(name):
        errors.append("playbook name must not contain whitespace")

    repos: list[str] = pb["repos"]
    for repo in repos:
        if not repo:
            errors.append("empty repo entry")
        elif _has_whitespace(repo):
            errors.append(f"repo entry must not contain whitespace: {repo}")

    steps: list[dict[str, Any]] = pb["steps"]
    if not steps:
        errors.append("playbook must define at least one step")

    seen_ids: list[str] = []
    id_to_index: dict[str, int] = {}
    for idx, step in enumerate(steps):
        step_id = step["id"]
        if not step_id:
            errors.append(f"step {idx} missing id")
        elif _has_whitespace(step_id):
            errors.append(f"step id must not contain whitespace: {step_id}")
        elif step_id in seen_ids:
            errors.append(f"duplicate step id: {step_id}")
        else:
            seen_ids.append(step_id)
            id_to_index[step_id] = idx

        kind = step["playbook"]
        if kind and kind not in _VALID_PLAYBOOK_KINDS:
            errors.append(f"unknown playbook kind on step {step_id}: {kind}")

        repo = step["repo"]
        if repo and _has_whitespace(repo):
            errors.append(f"invalid repo on step {step_id}: {repo}")
        elif repo and repos and repo not in repos:
            errors.append(f"undeclared repo on step {step_id}: {repo}")

        branch = step["branch"]
        if branch and _has_whitespace(branch):
            errors.append(f"invalid branch on step {step_id}: {branch}")

        gate = step["gate"]
        if gate and _has_whitespace(gate):
            errors.append(f"invalid gate on step {step_id}: {gate}")

    for step in steps:
        step_id = step["id"]
        for dep in step["depends_on"]:
            if dep == step_id and step_id:
                errors.append(f"step cannot depend on itself: {step_id}")
            elif dep not in seen_ids:
                errors.append(f"unknown dependency on step {step_id}: {dep}")

    state = [0] * len(steps)  # 0=unvisited, 1=visiting, 2=done

    def _has_cycle_from(idx: int) -> bool:
        if state[idx] == 1:
            return True
        if state[idx] == 2:
            return False
        state[idx] = 1
        for dep in steps[idx]["depends_on"]:
            dep_idx = id_to_index.get(dep)
            if dep_idx is not None and _has_cycle_from(dep_idx):
                return True
        state[idx] = 2
        return False

    for idx in range(len(steps)):
        if state[idx] == 0 and _has_cycle_from(idx):
            errors.append(f"cyclic dependency detected starting at step: {steps[idx]['id']}")

    return {
        "ok": True,
        "valid": len(errors) == 0,
        "errors": errors,
        "step_count": len(steps),
        "backend": "python_fallback",
    }


def lint_playbook(
    playbook: Mapping[str, Any],
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Lint a multi-repo autopilot playbook spec via native Blood S0 or Python fallback."""
    if not _env_disabled():
        binary = resolve_play_lint_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is not None:
            normalized = _normalize_playbook_payload(playbook)
            native = _invoke_native(binary, {"op": "lint_playbook", "playbook": normalized})
            if native is not None:
                return native
    return _lint_playbook_python(playbook)


def self_test(
    *,
    binary_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Report backend readiness for ``play_lint_s0``."""
    if not _env_disabled():
        binary = resolve_play_lint_s0_binary(binary_path=binary_path, repo_root=repo_root)
        if binary is not None:
            native = _invoke_native(binary, {"op": "self_test"})
            if native is not None:
                return native
    return {
        "ok": True,
        "backend": "python_fallback",
        "engine": "play_lint_s0",
        "version": "0.1.0",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lint a multi-repo autopilot playbook JSON spec.")
    parser.add_argument("--input", dest="input_path", default="", help="Path to JSON playbook file (defaults to stdin).")
    parser.add_argument("--self-test", action="store_true", help="Run backend self-test.")
    args = parser.parse_args(argv)

    if args.self_test:
        print(json.dumps(self_test()))
        return 0

    try:
        raw = Path(args.input_path).read_text(encoding="utf-8") if args.input_path else sys.stdin.read()
    except OSError as exc:
        print(json.dumps({"ok": False, "error": str(exc), "error_code": "IO_ERROR"}))
        return 1

    if not raw.strip():
        print(json.dumps({"ok": False, "error": "empty JSON input", "error_code": "EMPTY_INPUT"}))
        return 1

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        print(json.dumps({"ok": False, "error": "invalid JSON input", "error_code": "INVALID_JSON"}))
        return 1

    if not isinstance(payload, dict):
        print(json.dumps({"ok": False, "error": "playbook payload must be a JSON object", "error_code": "INVALID_JSON"}))
        return 1

    result = lint_playbook(payload)
    print(json.dumps(result))
    return 0 if result.get("valid") else 1


if __name__ == "__main__":
    raise SystemExit(main())
