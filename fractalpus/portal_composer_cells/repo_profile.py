from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fractalpus.portal_composer_cells.constants import _LEGACY_RULE_CANDIDATES
from fractalpus.portal_composer_cells.io_utils import _read_json_safe
from fractalpus.portal_composer_cells.models import RepoProfileFacts


def _safe_list_names(directory: Path, *, limit: int = 128) -> set[str]:
    names: set[str] = set()
    try:
        if not directory.is_dir():
            return names
        with os.scandir(directory) as it:
            for idx, entry in enumerate(it):
                if idx >= limit:
                    break
                names.add(entry.name.lower())
    except OSError:
        return names
    return names


def _detect_repo_profile(repo_root: Path, ops_dir: Path) -> RepoProfileFacts:
    top_names = _safe_list_names(repo_root)
    stacks: list[str] = []

    has_pyproject = "pyproject.toml" in top_names
    has_python = (
        has_pyproject
        or "setup.py" in top_names
        or "requirements.txt" in top_names
        or any(n.endswith(".py") for n in top_names)
    )
    if has_python:
        stacks.append("python")

    has_rust = "cargo.toml" in top_names or (repo_root / "rust" / "ghost_hands" / "Cargo.toml").is_file()
    if has_rust:
        stacks.append("rust")

    pkg_json_data = _read_json_safe(repo_root / "package.json") if "package.json" in top_names else None
    has_node_ts = (
        pkg_json_data is not None
        or "tsconfig.json" in top_names
        or "pnpm-lock.yaml" in top_names
        or "bun.lockb" in top_names
    )
    if has_node_ts:
        stacks.append("node_ts")

    web_markers = {"index.html", "vite.config.ts", "vite.config.js", "next.config.js", "next.config.mjs", "next.config.ts", "svelte.config.js"}
    has_web_ui = bool(top_names & web_markers)
    if not has_web_ui and pkg_json_data is not None:
        deps: dict[str, Any] = {}
        for section in ("dependencies", "devDependencies"):
            sec = pkg_json_data.get(section)
            if isinstance(sec, dict):
                deps.update(sec)
        if any(k in deps for k in ("react", "vue", "svelte", "next", "vite", "astro", "solid-js")):
            has_web_ui = True
    if has_web_ui:
        stacks.append("web_ui")

    media_markers = {"ffmpeg.yaml", "remotion.config.ts", "remotion.config.js"}
    has_media = bool(top_names & media_markers)
    if not has_media and pkg_json_data is not None:
        all_deps = {
            **dict(pkg_json_data.get("dependencies") or {}),
            **dict(pkg_json_data.get("devDependencies") or {}),
        }
        if any(k in all_deps for k in ("remotion", "@remotion/core", "fluent-ffmpeg")):
            has_media = True
    if not has_media:
        for ext_dir in (repo_root / "assets", repo_root / "media", repo_root / "videos"):
            if ext_dir.is_dir():
                sub = _safe_list_names(ext_dir, limit=64)
                if any(n.endswith((".mp4", ".mov", ".webm", ".mkv", ".wav", ".aep", ".prproj")) for n in sub):
                    has_media = True
                    break
    if has_media:
        stacks.append("media_video")

    game_markers = {"project.godot", "unitypackage", "assets.meta"}
    has_game = bool(top_names & game_markers) or any(
        n.endswith((".uproject", ".godot", ".unity")) for n in top_names
    )
    if not has_game and (repo_root / "Assets").is_dir() and (repo_root / "ProjectSettings").is_dir():
        has_game = True
    if has_game:
        stacks.append("game_graphics")

    if "go.mod" in top_names:
        stacks.append("go")

    ml_markers = {"notebooks", "models", "datasets", "train.py", "evaluate.py"}
    has_ml = bool(top_names & ml_markers)
    if not has_ml and has_pyproject:
        try:
            text = (repo_root / "pyproject.toml").read_text(encoding="utf-8", errors="replace")[:16384].lower()
            if any(tok in text for tok in ("torch", "tensorflow", "scikit-learn", "transformers", "jax", "pandas")):
                has_ml = True
        except OSError:
            pass
    if has_ml:
        stacks.append("ml_data")

    legacy_found: list[str] = []
    for rel_path in _LEGACY_RULE_CANDIDATES:
        if (repo_root / rel_path).is_file():
            legacy_found.append(rel_path)

    is_self = (repo_root / "fractalpus" / "portal_composer.py").is_file() or (
        (repo_root / "fractalpus").is_dir() and (repo_root / "fractalpus.config.json").is_file()
    )
    has_ops_dir = ops_dir.is_dir()
    has_active_mission = (ops_dir / "MISSION.json").is_file()
    has_git_dir = (repo_root / ".git").exists()

    return RepoProfileFacts(
        repo_name=repo_root.name or str(repo_root),
        is_fractalpus_self=is_self,
        stacks=tuple(stacks),
        legacy_rule_files=tuple(legacy_found),
        has_ops_dir=has_ops_dir,
        has_active_mission=has_active_mission,
        has_git_dir=has_git_dir,
    )
