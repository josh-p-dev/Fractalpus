"""Cross-OS zero-username hook runner for `.codex/hooks.json` (pure Python stdlib).

Stamped into `<repo>/.codex/run_hook.py` by `fractalpus init` or `/init-org` so
committed `.codex/hooks.json` NEVER hardcodes machine-local usernames or OS
user-directory prefixes and works identically on Windows, macOS, and Linux
(including from nested subdirectories via parent-directory traversal!) whether
`fractalpus` is installed per-repo (`.agents/plugins/fractalpus/`) or globally
(`~/.gemini/config/plugins/fractalpus/`).

Executes the target hook in-process via `runpy.run_path` (zero extra subprocess spawn).
Surfaces a visible stderr diagnostic if the target hook cannot be located or crashes,
and fails closed for security/governance guard hooks.
"""
from __future__ import annotations

import json
import os
import runpy
import sys
from pathlib import Path

FAIL_CLOSED_HOOKS = frozenset(
    {
        "guard_universal_safety.py",
        "fractal_topology_guard.py",
        "shift_staleness_guard.py",
        "wire_lexicon_guard.py",
    }
)


def _find_hook_script(script_name: str) -> Path | None:
    safe_name = Path(script_name).name
    repo_root = Path(__file__).resolve().parent.parent
    candidates: list[Path] = []

    env_root = os.environ.get("FRACTALPUS_ROOT", "").strip()
    if env_root:
        candidates.append(Path(env_root) / "hooks" / safe_name)

    candidates.append(repo_root / ".agents" / "plugins" / "fractalpus" / "hooks" / safe_name)
    candidates.append(Path.home() / ".gemini" / "config" / "plugins" / "fractalpus" / "hooks" / safe_name)
    candidates.append(repo_root / ".agents" / "hooks" / safe_name)
    candidates.append(repo_root / "hooks" / safe_name)

    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _emit_fail_closed(reason: str) -> None:
    payload = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    sys.stdout.write(json.dumps(payload))


def main() -> None:
    if len(sys.argv) < 2:
        sys.stderr.write("[fractalpus/run_hook] missing target hook script argument\n")
        sys.stdout.write("{}")
        return
    safe_name = Path(sys.argv[1]).name
    target = _find_hook_script(safe_name)
    if target is None:
        reason = f"hook script {safe_name!r} not found in repo or global plugin"
        sys.stderr.write(f"[fractalpus/run_hook] ERROR: {reason}\n")
        if safe_name in FAIL_CLOSED_HOOKS:
            _emit_fail_closed(reason)
        else:
            sys.stdout.write("{}")
        return
    sys.argv = [str(target), *sys.argv[2:]]
    try:
        runpy.run_path(str(target), run_name="__main__")
    except SystemExit:
        raise
    except Exception as exc:
        reason = f"ERROR running {target.name}: {exc}"
        sys.stderr.write(f"[fractalpus/run_hook] {reason}\n")
        if safe_name in FAIL_CLOSED_HOOKS:
            _emit_fail_closed(reason)
        else:
            sys.stdout.write("{}")


if __name__ == "__main__":
    main()
