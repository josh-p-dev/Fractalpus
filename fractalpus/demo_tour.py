"""10-second zero-cost offline tour of a repository and Fractalpus readiness.

Pure Python 3.10+ stdlib. Runs real, read-only local probes with zero network
calls, zero fabricated metrics, and zero secret exposure.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

_API_KEY_ENV_VARS: tuple[str, ...] = (
    "OPENROUTER_API_KEY",
    "JEV_API_KEY",
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "ELEVENLABS_API_KEY",
)

_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "dist",
        "build",
        "target",
        ".ops",
    }
)

_EXT_TO_LANGUAGE: dict[str, str] = {
    ".py": "Python",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".rs": "Rust",
    ".go": "Go",
    ".blood": "Blood",
    ".c": "C",
    ".h": "C",
    ".cpp": "C++",
    ".cc": "C++",
    ".hpp": "C++",
    ".java": "Java",
    ".rb": "Ruby",
    ".sh": "Shell",
    ".ps1": "PowerShell",
}

_HIGHLIGHTED_PACK_IDS: frozenset[str] = frozenset(
    {"podcast-studio", "podcast-longform-portal"}
)


def _safe_read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def _run_git(repo_root: Path, args: list[str]) -> str | None:
    if shutil.which("git") is None:
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _detect_languages_and_runners(repo_root: Path) -> tuple[list[str], list[str]]:
    # Softly delegate to fractalpus.stack_profiler if available on this branch.
    try:
        profiler = importlib.import_module("fractalpus.stack_profiler")
        profile_fn = getattr(profiler, "profile_repo", None)
        if callable(profile_fn):
            raw = profile_fn(repo_root)
            if isinstance(raw, dict):
                langs = [str(x) for x in raw.get("languages", []) if x]
                runners = [str(x) for x in raw.get("test_runners", []) if x]
                if langs or runners:
                    return langs, runners
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
        logging.getLogger(__name__).debug(
            "stack_profiler unavailable, using stdlib fallback: %s", exc
        )

    lang_counts: dict[str, int] = {}
    scanned = 0
    max_files = 4000

    for current_root, dirs, files in os.walk(repo_root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
        for fname in files:
            scanned += 1
            ext = Path(fname).suffix.lower()
            lang = _EXT_TO_LANGUAGE.get(ext)
            if lang:
                lang_counts[lang] = lang_counts.get(lang, 0) + 1
            if scanned >= max_files:
                break
        if scanned >= max_files:
            break

    languages = [
        lang for lang, _ in sorted(lang_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    runners: list[str] = []
    pyproject = repo_root / "pyproject.toml"
    pytest_ini = repo_root / "pytest.ini"
    setup_cfg = repo_root / "setup.cfg"
    if pytest_ini.is_file() or (repo_root / "tests").is_dir():
        if "Python" in languages or pyproject.is_file():
            runners.append("pytest")
    elif pyproject.is_file():
        try:
            text = pyproject.read_text(encoding="utf-8", errors="ignore")
            if "pytest" in text:
                runners.append("pytest")
        except OSError:
            pass
    elif setup_cfg.is_file():
        try:
            if "pytest" in setup_cfg.read_text(encoding="utf-8", errors="ignore"):
                runners.append("pytest")
        except OSError:
            pass

    pkg_json = _safe_read_json(repo_root / "package.json")
    if pkg_json:
        deps: dict[str, Any] = {}
        for section in ("dependencies", "devDependencies"):
            val = pkg_json.get(section)
            if isinstance(val, dict):
                deps.update(val)
        scripts = pkg_json.get("scripts")
        test_script = scripts.get("test", "") if isinstance(scripts, dict) else ""
        if "vitest" in deps or "vitest" in str(test_script):
            runners.append("vitest")
        if "jest" in deps or "jest" in str(test_script):
            runners.append("jest")

    if (repo_root / "Cargo.toml").is_file():
        runners.append("cargo test")
    if (repo_root / "go.mod").is_file():
        runners.append("go test")
    if (repo_root / "package.blood").is_file() or (repo_root / "workspace.blood").is_file():
        runners.append("blood test")

    # Preserve order while deduplicating.
    deduped_runners = list(dict.fromkeys(runners))
    return languages, deduped_runners


def _probe_repo(repo_root: Path) -> dict[str, Any]:
    languages, test_runners = _detect_languages_and_runners(repo_root)

    branch = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    worktree_out = _run_git(repo_root, ["worktree", "list", "--porcelain"])
    if worktree_out is not None:
        worktree_count = sum(
            1 for line in worktree_out.splitlines() if line.startswith("worktree ")
        )
        is_git_repo = True
    else:
        worktree_count = 0
        is_git_repo = branch is not None

    ops_cfg_path = repo_root / ".ops" / "fractalpus.json"
    ops_cfg = _safe_read_json(ops_cfg_path)
    initialized = ops_cfg is not None

    autonomy_profile: str | None = None
    models_summary: dict[str, str] = {}
    if ops_cfg:
        raw_profile = ops_cfg.get("autonomy_profile") or ops_cfg.get("profile")
        if isinstance(raw_profile, str) and raw_profile.strip():
            autonomy_profile = raw_profile.strip()
        raw_models = ops_cfg.get("models")
        if isinstance(raw_models, dict):
            for tier in ("l0", "l1", "l2", "worker"):
                val = raw_models.get(tier)
                if isinstance(val, str) and val.strip():
                    models_summary[tier] = val.strip()

    return {
        "path": str(repo_root),
        "name": repo_root.name or str(repo_root),
        "languages": languages,
        "test_runners": test_runners,
        "is_git_repo": is_git_repo,
        "git_branch": branch,
        "worktree_count": worktree_count,
        "initialized": initialized,
        "autonomy_profile": autonomy_profile,
        "models": models_summary,
    }


def _probe_accelerators() -> dict[str, Any]:
    api_keys = {
        var: bool(os.environ.get(var, "").strip()) for var in _API_KEY_ENV_VARS
    }
    return {
        "python_version": platform.python_version(),
        "platform": sys.platform,
        "tools": {
            "git": shutil.which("git") is not None,
            "gh": shutil.which("gh") is not None,
            "codex": shutil.which("codex") is not None,
        },
        "api_keys_present": api_keys,
    }


def _probe_tts(api_keys_present: dict[str, bool]) -> dict[str, Any]:
    # Softly call fractalpus.podcast.tts_providers.router if merged.
    try:
        router = importlib.import_module("fractalpus.podcast.tts_providers.router")
        for fn_name in ("probe_tts_providers", "probe_tts", "probe_available_providers"):
            probe_fn = getattr(router, fn_name, None)
            if callable(probe_fn):
                result = probe_fn()
                if isinstance(result, dict):
                    return {"source": "tts_providers.router", **result}
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
        logging.getLogger(__name__).debug(
            "tts_providers.router unavailable, using stdlib fallback: %s", exc
        )

    os_native_engine: str | None = None
    if sys.platform == "win32":
        if shutil.which("powershell") or shutil.which("pwsh"):
            os_native_engine = "windows-sapi"
    elif sys.platform == "darwin":
        if shutil.which("say"):
            os_native_engine = "macos-say"
    else:
        for candidate in ("espeak-ng", "espeak", "spd-say"):
            if shutil.which(candidate):
                os_native_engine = candidate
                break

    cloud_keys = {
        "gemini": bool(api_keys_present.get("GEMINI_API_KEY", False)),
        "openai": bool(api_keys_present.get("OPENAI_API_KEY", False)),
        "elevenlabs": bool(api_keys_present.get("ELEVENLABS_API_KEY", False)),
    }

    if any(cloud_keys.values()):
        recommended = "cloud-tts"
    elif os_native_engine:
        recommended = f"os-native ({os_native_engine}, $0)"
    else:
        recommended = "script-only ($0)"

    return {
        "source": "stdlib-fallback",
        "os_native_available": os_native_engine is not None,
        "os_native_engine": os_native_engine,
        "cloud_keys_present": cloud_keys,
        "script_only_fallback": True,
        "recommended_mode": recommended,
    }


def _probe_smartscripts(repo_root: Path) -> dict[str, Any]:
    repo_packs_dir = repo_root / "smartscripts" / "packs"
    pkg_packs_dir = Path(__file__).resolve().parent.parent / "smartscripts" / "packs"

    if repo_packs_dir.is_dir():
        packs_dir = repo_packs_dir
        source = "repo"
    elif pkg_packs_dir.is_dir():
        packs_dir = pkg_packs_dir
        source = "package"
    else:
        return {"source": "none", "packs_dir": None, "packs": []}

    seen_paths: set[Path] = set()
    candidates: list[tuple[str, Path]] = []
    for pack_file in packs_dir.rglob("*.smartscript.json"):
        if not pack_file.is_file():
            continue
        try:
            resolved_path = pack_file.resolve()
        except OSError:
            continue
        if resolved_path in seen_paths:
            continue
        seen_paths.add(resolved_path)
        rel_posix = pack_file.relative_to(packs_dir).as_posix()
        candidates.append((rel_posix, pack_file))

    candidates.sort(key=lambda item: item[0])

    packs: list[dict[str, Any]] = []
    for rel_posix, pack_file in candidates:
        data = _safe_read_json(pack_file)
        if not data:
            continue
        pack_id = str(data.get("id") or pack_file.stem.replace(".smartscript", ""))
        rel_parts = rel_posix.split("/")
        stages_raw = data.get("stages")
        stages: list[dict[str, str]] = []
        if isinstance(stages_raw, list):
            for st in stages_raw:
                if isinstance(st, dict):
                    stages.append(
                        {
                            "id": str(st.get("id", "")),
                            "tier": str(st.get("tier", "")),
                        }
                    )
        packs.append(
            {
                "id": pack_id,
                "name": str(data.get("name", pack_id)),
                "schema": str(data.get("schema", "")),
                "path": rel_posix,
                "category": rel_parts[0] if len(rel_parts) > 1 else "root",
                "highlighted": pack_id in _HIGHLIGHTED_PACK_IDS,
                "stages": stages,
            }
        )

    return {
        "source": source,
        "packs_dir": str(packs_dir),
        "packs": packs,
    }


def _probe_health(repo_root: Path) -> dict[str, Any]:
    hooks_dir = repo_root / "hooks"
    hook_files = (
        sorted(p.name for p in hooks_dir.iterdir() if p.is_file())
        if hooks_dir.is_dir()
        else []
    )
    return {
        "fractalpus_config_json": (repo_root / "fractalpus.config.json").is_file(),
        "ops_fractalpus_json": (repo_root / ".ops" / "fractalpus.json").is_file(),
        "agents_md": (repo_root / "AGENTS.md").is_file(),
        "hooks_dir_present": hooks_dir.is_dir(),
        "hook_file_count": len(hook_files),
    }


def _build_next_steps(
    repo_info: dict[str, Any], accelerators: dict[str, Any]
) -> list[dict[str, str]]:
    steps: list[dict[str, str]] = []
    if not repo_info.get("initialized"):
        steps.append(
            {
                "command": "fractalpus init --interactive",
                "why": "Pick your autonomy profile (careful / balanced / high / ultra-aggro) and initialize .ops/fractalpus.json.",
            }
        )
    steps.append(
        {
            "command": "fractalpus doctor",
            "why": "Verify hooks, worktree hygiene, and CLI readiness.",
        }
    )
    steps.append(
        {
            "command": "/fractalpus",
            "why": "Launch a dedicated pinned [L0] project lead in chat.",
        }
    )
    steps.append(
        {
            "command": "/podcast",
            "why": "Generate an audio or script briefing of this repo without reading raw logs.",
        }
    )
    api_keys = accelerators.get("api_keys_present", {})
    if not any(api_keys.values()):
        steps.append(
            {
                "command": "/setup-keys",
                "why": "Optionally configure OpenRouter, Jev, or cloud TTS keys securely.",
            }
        )
    return steps


def run_demo_tour(repo_root: str | Path = ".") -> dict[str, Any]:
    """Run an offline, zero-cost readiness tour of ``repo_root``."""
    resolved = Path(repo_root).resolve()
    repo_info = _probe_repo(resolved)
    accelerators = _probe_accelerators()
    tts = _probe_tts(accelerators["api_keys_present"])
    smartscripts = _probe_smartscripts(resolved)
    health = _probe_health(resolved)
    next_steps = _build_next_steps(repo_info, accelerators)

    return {
        "schema": "fractalpus.demo.v1",
        "offline": True,
        "cost_usd": 0,
        "repo": repo_info,
        "stack_profile": {
            "languages": repo_info["languages"],
            "test_runners": repo_info["test_runners"],
        },
        "accelerators": accelerators,
        "tts": tts,
        "smartscripts": smartscripts,
        "health": health,
        "next_steps": next_steps,
    }


def format_demo_tour(report: dict[str, Any]) -> str:
    """Format a ``run_demo_tour`` report into crisp, human-readable text."""
    repo = report.get("repo", {})
    acc = report.get("accelerators", {})
    tts = report.get("tts", {})
    ss = report.get("smartscripts", {})
    health = report.get("health", {})
    next_steps = report.get("next_steps", [])

    lines: list[str] = [
        "Fractalpus 10-Second Offline Tour ($0, zero network calls)",
        "=" * 58,
        "",
        "1. Repo Stack & Topology",
        f"   Repo:         {repo.get('name', '?')} ({repo.get('path', '?')})",
        f"   Languages:    {', '.join(repo.get('languages', [])) or 'none detected'}",
        f"   Test runners: {', '.join(repo.get('test_runners', [])) or 'none detected'}",
        f"   Git:          branch={repo.get('git_branch') or 'n/a'} | worktrees={repo.get('worktree_count', 0)}",
        f"   Initialized:  {'yes' if repo.get('initialized') else 'no (.ops/fractalpus.json not found)'}",
    ]
    if repo.get("autonomy_profile"):
        lines.append(f"   Profile:      {repo['autonomy_profile']}")
    if repo.get("models"):
        model_str = ", ".join(f"{k}={v}" for k, v in repo["models"].items())
        lines.append(f"   Models:       {model_str}")

    tools = acc.get("tools", {})
    keys = acc.get("api_keys_present", {})
    present_keys = [k for k, v in keys.items() if v]
    lines.extend(
        [
            "",
            "2. Accelerators & TTS Readiness",
            f"   Python:       {acc.get('python_version', '?')} ({acc.get('platform', '?')})",
            f"   CLI tools:    git={'yes' if tools.get('git') else 'no'}, gh={'yes' if tools.get('gh') else 'no'}, codex={'yes' if tools.get('codex') else 'no'}",
            f"   API keys set: {', '.join(present_keys) if present_keys else 'none (offline $0 mode ready)'}",
            f"   TTS mode:     {tts.get('recommended_mode', 'script-only ($0)')} [probe: {tts.get('source', 'stdlib-fallback')}]",
        ]
    )

    packs = ss.get("packs", [])
    lines.extend(
        [
            "",
            f"3. Modular SmartScripts ({len(packs)} pack(s), source={ss.get('source', 'none')})",
        ]
    )
    if not packs:
        lines.append("   No *.smartscript.json packs found.")
    else:
        for pack in packs:
            star = "* " if pack.get("highlighted") else "  "
            stages = pack.get("stages", [])
            stage_str = " -> ".join(
                f"{s['id']}[{s['tier']}]" if s.get("tier") else s.get("id", "?")
                for s in stages
            )
            lines.append(
                f"   {star}{pack.get('id')} ({pack.get('schema', 'unknown')}): {pack.get('name', '')}"
            )
            if stage_str:
                lines.append(f"       Pipeline: {stage_str}")

    lines.extend(
        [
            "",
            "4. Health Check Summary",
            f"   fractalpus.config.json: {'present' if health.get('fractalpus_config_json') else 'missing'}",
            f"   .ops/fractalpus.json:   {'present' if health.get('ops_fractalpus_json') else 'missing'}",
            f"   AGENTS.md:              {'present' if health.get('agents_md') else 'missing'}",
            f"   hooks/:                 {'present' if health.get('hooks_dir_present') else 'missing'} ({health.get('hook_file_count', 0)} file(s))",
            "",
            "5. Tailored Next Steps",
        ]
    )
    for step in next_steps:
        lines.append(f"   - {step['command']}")
        lines.append(f"     {step['why']}")

    return "\n".join(lines)
