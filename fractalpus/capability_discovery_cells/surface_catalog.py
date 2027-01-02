"""Dynamic surface catalog discovery, prompt presets, untapped suggestions, and compass."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.capability_discovery_cells.guide_navigator import (
    build_guide_recommendations,
)


def discover_prompt_presets(
    repo_root: Path,
    *,
    user_prompts_dir: Path | None = None,
    facade: Any,
) -> list[dict[str, str]]:
    """Discover builtin, repo, and user prompt presets emitting only name/source/description."""
    presets: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    try:
        from fractalpus.prompts.presets import list_builtin_presets  # type: ignore[import-not-found]

        builtin_items = list_builtin_presets()
    except (ImportError, OSError, RuntimeError, ValueError, TypeError):
        builtin_items = []

    if isinstance(builtin_items, Sequence) and not isinstance(builtin_items, (str, bytes)):
        for item in builtin_items:
            name = ""
            desc = ""
            if isinstance(item, Mapping):
                name = str(item.get("name") or item.get("id") or "").strip()
                desc = " ".join(str(item.get("description") or item.get("summary") or "").split())[:160]
            elif isinstance(item, str):
                name = item.strip()
            else:
                name = str(getattr(item, "name", "") or getattr(item, "id", "") or "").strip()
                desc = " ".join(str(getattr(item, "description", "") or "").split())[:160]
            if not name or ("builtin", name) in seen:
                continue
            seen.add(("builtin", name))
            entry: dict[str, str] = {"name": name, "source": "builtin"}
            if desc:
                entry["description"] = desc
            presets.append(entry)

    allowed_exts = {".md", ".txt", ".json"}
    ops_dir = facade._resolve_ops_dir(repo_root)
    scan_dirs: list[tuple[str, Path]] = [
        ("repo", ops_dir / "prompts"),
        (
            "user",
            Path(user_prompts_dir)
            if user_prompts_dir is not None
            else (Path.home() / ".config" / "fractalpus" / "prompts"),
        ),
    ]
    for source, pdir in scan_dirs:
        if not pdir.is_dir():
            continue
        try:
            files = sorted(pdir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for fpath in files:
            if not fpath.is_file() or fpath.suffix.lower() not in allowed_exts:
                continue
            if fpath.name.startswith("."):
                continue
            name = fpath.stem.strip()
            if not name or (source, name) in seen:
                continue
            seen.add((source, name))
            entry = {"name": name, "source": source}
            desc = facade._extract_prompt_description(fpath)
            if desc:
                entry["description"] = desc
            presets.append(entry)

    return presets


def build_recommended_untapped(
    repo_context: Mapping[str, Any],
    *,
    skills: Sequence[Mapping[str, str]],
    prompt_presets: Sequence[Mapping[str, str]],
    ledger: Mapping[str, Any],
    smartscripts: Sequence[str] = (),
    cli_commands: Sequence[str] = (),
    repo_root: str | Path | None = None,
    skill_prefs: Mapping[str, Any] | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Recommend untapped high-leverage superpowers tailored to repo stack, ledger, and skill prefs."""
    return build_guide_recommendations(
        repo_context,
        skills=skills,
        smartscripts=smartscripts,
        cli_commands=cli_commands,
        prompt_presets=prompt_presets,
        ledger=ledger,
        repo_root=repo_root,
        skill_prefs=skill_prefs,
        limit=limit,
    )


def build_surface_catalog(
    repo_root: str | Path,
    *,
    plugin_root: Path | None = None,
    user_prompts_dir: Path | None = None,
    facade: Any,
) -> dict[str, Any]:
    """Build a JSON-serializable catalog dynamically discovering Fractalpus surfaces."""
    root = Path(repo_root).expanduser().resolve()
    p_root = Path(plugin_root).expanduser().resolve() if plugin_root is not None else facade._resolve_default_plugin_root()
    u_prompts = (
        Path(user_prompts_dir).expanduser().resolve()
        if user_prompts_dir is not None
        else (Path.home() / ".config" / "fractalpus" / "prompts")
    )
    ops_dir = facade._resolve_ops_dir(root)
    cache_key = json.dumps(
        (root.as_posix(), p_root.as_posix(), u_prompts.as_posix()),
        separators=(",", ":"),
    )

    def _manifest_fn() -> dict[str, Any]:
        return facade.collect_capability_manifest(
            files=(
                root / "AGENTS.md",
                ops_dir / "fractalpus.json",
                ops_dir / "capability_ledger.json",
                ops_dir / "capability_ledger.jsonl",
                ops_dir / "skill_prefs.json",
                ops_dir / "graveyard.jsonl",
                ops_dir / "routing_ledger.jsonl",
            ),
            dirs=(
                ops_dir / "prompts",
                u_prompts,
                p_root / "fractalpus" / "commands",
                root / ".github" / "workflows",
            ),
            nested_skill_dirs=(p_root / "skills", root / "skills"),
            nested_smartscript_dirs=(ops_dir / "smartscripts", p_root / "smartscripts"),
            read_bytes_for_hash=False,
        )

    def _build_fn() -> dict[str, Any]:
        skills = facade._discover_skills(root, p_root)
        smartscripts = facade._discover_smartscripts(root, p_root)
        prompt_presets = facade._discover_prompt_presets(root, user_prompts_dir=user_prompts_dir)
        cli_commands = facade._discover_cli_commands(p_root)
        repo_signals = facade._detect_repo_signals(root)
        ledger = facade._summarize_capability_ledger(root)
        repo_context: dict[str, Any] = dict(repo_signals)
        repo_context["capability_ledger"] = ledger
        recommended_untapped = build_recommended_untapped(
            repo_context,
            skills=skills,
            prompt_presets=prompt_presets,
            ledger=ledger,
            smartscripts=smartscripts,
            cli_commands=cli_commands,
            repo_root=root,
        )
        return {
            "schema": "FractalpusSurfaceCatalog.v1",
            "skills": skills,
            "smartscripts": smartscripts,
            "prompt_presets": prompt_presets,
            "cli_commands": cli_commands,
            "repo_context": repo_context,
            "recommended_untapped": recommended_untapped,
        }

    return facade.load_or_build_capability_index(
        cache_key,
        manifest_fn=_manifest_fn,
        build_fn=_build_fn,
        cache=facade._SURFACE_CATALOG_CACHE,
        persist=False,
    )


def render_capability_compass(
    repo_root: str | Path,
    *,
    max_tokens: int = 240,
    plugin_root: Path | None = None,
    facade: Any,
) -> str:
    """Render a compact Dynamic Capability Compass guaranteed to be strictly <250 tokens."""
    catalog = facade.build_surface_catalog(repo_root, plugin_root=plugin_root)
    return facade._render_capability_compass_from_catalog(catalog, max_tokens=max_tokens)
