"""Cross-OS zero-username hook runner for `.codex/hooks.json` (pure Python stdlib).

Stamped into `<repo>/.codex/run_hook.py` by `fractalpus init` or `/init-org` so
committed `.codex/hooks.json` NEVER hardcodes machine-local usernames or OS
user-directory prefixes and works identically on Windows, macOS, and Linux
(including from nested subdirectories via parent-directory traversal!) whether
`fractalpus` is installed per-repo (`.agents/plugins/fractalpus/`) or globally
(`~/.gemini/config/plugins/fractalpus/`).

Executes the target hook in-process via `runpy.run_path` (zero extra subprocess spawn).
Surfaces a visible stderr diagnostic if the target safety hook cannot be located.
"""
from __future__ import annotations

import os
import runpy
import sys
from pathlib import Path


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

    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def main() -> None:
    if len(sys.argv) < 2:
        sys.stderr.write("[fractalpus/run_hook] missing target hook script argument\n")
        sys.stdout.write("{}")
        return
    target = _find_hook_script(sys.argv[1])
    if target is None:
        sys.stderr.write(
            f"[fractalpus/run_hook] WARNING: hook script {sys.argv[1]!r} not found in repo or global plugin\n"
        )
        sys.stdout.write("{}")
        return
    sys.argv = [str(target), *sys.argv[2:]]
    try:
        runpy.run_path(str(target), run_name="__main__")
    except SystemExit as exc:
        raise exc
    except Exception as exc:
        sys.stderr.write(f"[fractalpus/run_hook] ERROR running {target.name}: {exc}\n")
        sys.stdout.write("{}")


if __name__ == "__main__":
    main()
