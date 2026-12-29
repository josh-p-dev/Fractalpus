"""CLI entry point for Fractalpus (`fractalpus = fractalpus.cli:main`)."""
from __future__ import annotations

import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import argparse
    from pathlib import Path
    from typing import Any

_cli_mod_cache = None


def _get_cli_mod() -> Any:
    global _cli_mod_cache
    if _cli_mod_cache is None:
        from ._paths import load_plugin_script

        _cli_mod_cache = load_plugin_script("fractalpus_cli")
    return _cli_mod_cache


def _parse_status_fast_args(rest: list[str]) -> tuple[str | None, str | None, bool] | None:
    """Parse `fractalpus status` flags without importing argparse.

    Returns ``(repo_arg, plugins_dir_arg, as_json)`` or ``None`` to fall back
    to ``fractalpus_cli.main`` (e.g. for ``-h``/``--help`` or unknown flags).
    """
    repo_arg: str | None = None
    plugins_dir_arg: str | None = None
    as_json = False
    i = 0
    n = len(rest)
    while i < n:
        tok = rest[i]
        if tok == "--json":
            as_json = True
            i += 1
        elif tok == "--repo":
            if i + 1 >= n:
                return None
            repo_arg = rest[i + 1]
            i += 2
        elif tok.startswith("--repo="):
            repo_arg = tok[len("--repo=") :]
            i += 1
        elif tok == "--plugins-dir":
            if i + 1 >= n:
                return None
            plugins_dir_arg = rest[i + 1]
            i += 2
        elif tok.startswith("--plugins-dir="):
            plugins_dir_arg = tok[len("--plugins-dir=") :]
            i += 1
        else:
            return None
    return (repo_arg, plugins_dir_arg, as_json)


def _fast_deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _fast_deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _fast_read_json_dict(path: Path) -> dict[str, Any] | None:
    import json

    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _fast_is_junction(path: Path) -> bool:
    import os
    import stat

    if hasattr(os.path, "isjunction"):
        try:
            if os.path.isjunction(path):
                return True
        except OSError:
            pass
    if os.name != "nt":
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    if not (file_attrs & reparse_flag):
        return False
    reparse_tag = getattr(st, "st_reparse_tag", None)
    mount_point_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
    if reparse_tag is not None:
        return reparse_tag == mount_point_tag
    if stat.S_ISLNK(st.st_mode):
        return False
    try:
        os.readlink(path)
        return True
    except OSError:
        return False


def _fast_detect_install_mode(path: Path) -> str:
    if _fast_is_junction(path):
        return "junction"
    if path.is_symlink():
        return "symlink"
    if path.exists():
        return "copy"
    return "not_installed"


def _fast_read_link_target(path: Path) -> str | None:
    import os

    try:
        raw = os.readlink(path)
    except OSError:
        return None
    if os.name == "nt":
        if raw.startswith("\\\\?\\UNC\\"):
            return "\\\\" + raw[len("\\\\?\\UNC\\") :]
        if raw.startswith("\\\\?\\"):
            return raw[len("\\\\?\\") :]
    return raw


def _fast_get_plugin_version(plugin_root: Path) -> str:
    meta = _fast_read_json_dict(plugin_root / "plugin.json")
    if meta:
        ver = meta.get("version")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    pyproject = plugin_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            raw = pyproject.read_text(encoding="utf-8")
            import re

            in_project = False
            for line in raw.splitlines():
                stripped = line.strip()
                if stripped.startswith("[") and stripped.endswith("]"):
                    in_project = stripped == "[project]"
                    continue
                if in_project:
                    m = re.match(r'^version\s*=\s*["\']([^"\']+)["\']\s*$', stripped)
                    if m:
                        return m.group(1).strip()
        except OSError:
            pass
    return "0.0.0"


def _fast_resolve_role_overrides(plugin_root: Path, repo_dir: Path) -> dict[str, str]:
    import os
    from pathlib import Path

    cfg: dict[str, Any] = _fast_read_json_dict(plugin_root / "fractalpus.config.json") or {}
    home = Path.home()
    user_env = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
    if user_env:
        user_paths = [Path(user_env).expanduser()]
    else:
        xdg_env = os.environ.get("XDG_CONFIG_HOME", "").strip()
        if xdg_env:
            user_paths = [Path(xdg_env) / "fractalpus" / "config.json", home / ".fractalpus" / "config.json"]
        else:
            user_paths = [home / ".config" / "fractalpus" / "config.json", home / ".fractalpus" / "config.json"]
    for p in user_paths:
        if p.is_file():
            loaded = _fast_read_json_dict(p)
            if loaded:
                cfg = _fast_deep_merge(cfg, loaded)
    for rel in (".ops/ORG_CONFIG.json", ".ops/fractalpus.json", ".ops/fractalpus.local.json"):
        p = repo_dir / rel
        if p.is_file():
            loaded = _fast_read_json_dict(p)
            if loaded:
                cfg = _fast_deep_merge(cfg, loaded)
    explicit_env = os.environ.get("FRACTALPUS_CONFIG", "").strip()
    if explicit_env:
        p = Path(explicit_env).expanduser()
        if p.is_file():
            loaded = _fast_read_json_dict(p)
            if loaded:
                cfg = _fast_deep_merge(cfg, loaded)

    raw_models = cfg.get("models")
    if not isinstance(raw_models, dict):
        return {}
    raw_overrides = raw_models.get("role_overrides")
    if not isinstance(raw_overrides, dict):
        return {}
    aliases = raw_models.get("aliases") if isinstance(raw_models.get("aliases"), dict) else {}
    effective_models = {
        k: v.strip()
        for k, v in raw_models.items()
        if isinstance(k, str) and isinstance(v, str)
    }
    if not effective_models.get("l3", "").strip():
        fb = (effective_models.get("worker") or effective_models.get("l2") or "").strip()
        if fb:
            effective_models["l3"] = fb
    if not effective_models.get("l3_subagent", "").strip():
        fb = (
            effective_models.get("subagent")
            or effective_models.get("worker")
            or effective_models.get("l3")
            or ""
        ).strip()
        if fb:
            effective_models["l3_subagent"] = fb

    def _apply_alias(model_id: str) -> str:
        val = aliases.get(model_id)
        if isinstance(val, str) and val.strip():
            return val.strip()
        return model_id

    tier_keys = ("l0", "l1", "l2", "l3", "l3_subagent", "worker", "subagent", "peer_sniper")
    resolved: dict[str, str] = {}
    for role, target in raw_overrides.items():
        if not isinstance(role, str) or not isinstance(target, str):
            continue
        role_clean = role.strip()
        target_clean = target.strip()
        if not role_clean or not target_clean:
            continue
        target_lower = target_clean.lower()
        if target_lower in tier_keys:
            tier_val = effective_models.get(target_lower, "").strip()
            resolved[role_clean] = _apply_alias(tier_val) if tier_val else target_clean
        else:
            resolved[role_clean] = _apply_alias(target_clean)
    return resolved


def _fast_detect_legacy_plugins(plugins_dir: Path) -> list[dict[str, Any]]:
    import json

    found: list[dict[str, Any]] = []
    if not plugins_dir.is_dir():
        return found
    manifest_relpaths = (
        ("plugin.json",),
        (".claude-plugin", "plugin.json"),
        (".codex-plugin", "plugin.json"),
    )
    entries = sorted(plugins_dir.iterdir(), key=lambda p: p.name.lower())
    for entry in entries:
        if entry.name.lower() == "fractalpus" or entry.name.startswith((".", "~-")):
            continue
        if not (entry.is_dir() or entry.is_symlink() or _fast_is_junction(entry)):
            continue
        meta = _fast_read_json_dict(entry / "plugin.json")
        plugin_name = str(meta.get("name") or "").strip() if meta else ""
        display_name = str(meta.get("displayName") or "").strip() if meta else ""
        plugin_version = str(meta.get("version") or "").strip() if meta and meta.get("version") is not None else None
        reasons: list[str] = []
        if "megaultraswarm" in entry.name.lower():
            reasons.append("legacy directory name matches 'megaultraswarm'")
        if "megaultraswarm" in plugin_name.lower():
            reasons.append("plugin.json name mentions 'megaultraswarm'")
        if "megaultraswarm" in display_name.lower():
            reasons.append("plugin.json displayName mentions 'megaultraswarm'")
        if plugin_name.lower() == "fractalpus":
            reasons.append("duplicates plugin.json name 'fractalpus'")
        if reasons:
            found.append({
                "name": entry.name,
                "path": str(entry),
                "plugin_name": plugin_name or None,
                "version": plugin_version,
                "install_mode": _fast_detect_install_mode(entry),
                "reason": "; ".join(reasons),
            })
    for entry in entries:
        if entry.name.lower() == "fractalpus" or entry.name.startswith((".", "~-")):
            continue
        if not (entry.is_dir() or entry.is_symlink() or _fast_is_junction(entry)):
            continue
        for rel_parts in manifest_relpaths:
            manifest_path = entry.joinpath(*rel_parts)
            if not (manifest_path.is_file() or manifest_path.is_symlink()):
                continue
            try:
                raw = manifest_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                found.append({
                    "name": entry.name,
                    "path": str(entry),
                    "manifest_path": str(manifest_path),
                    "plugin_name": None,
                    "version": None,
                    "install_mode": _fast_detect_install_mode(entry),
                    "reason": f"unreadable plugin.json ({manifest_path}): {exc}",
                    "corrupt": True,
                })
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                found.append({
                    "name": entry.name,
                    "path": str(entry),
                    "manifest_path": str(manifest_path),
                    "plugin_name": None,
                    "version": None,
                    "install_mode": _fast_detect_install_mode(entry),
                    "reason": f"malformed JSON in {manifest_path}: {exc}",
                    "corrupt": True,
                })
                continue
            if not isinstance(data, dict):
                found.append({
                    "name": entry.name,
                    "path": str(entry),
                    "manifest_path": str(manifest_path),
                    "plugin_name": None,
                    "version": None,
                    "install_mode": _fast_detect_install_mode(entry),
                    "reason": f"invalid plugin.json root (expected object, got {type(data).__name__}) in {manifest_path}",
                    "corrupt": True,
                })
    return found


def _handle_status_fast(repo_arg: str | None, plugins_dir_arg: str | None, as_json: bool) -> int:
    import json
    import os
    from pathlib import Path

    from ._paths import get_plugin_root
    from .status_reader import format_dad, read_status

    repo_dir = Path(repo_arg).expanduser().resolve() if repo_arg else Path.cwd().resolve()
    plugins_dir = (
        Path(plugins_dir_arg).expanduser().resolve()
        if plugins_dir_arg
        else (Path.home() / ".gemini" / "config" / "plugins")
    )
    plugin_root = get_plugin_root().resolve()
    upstream_version = _fast_get_plugin_version(plugin_root)
    installed_path = plugins_dir / "fractalpus"
    install_mode = _fast_detect_install_mode(installed_path)
    install_target = _fast_read_link_target(installed_path) if install_mode in ("junction", "symlink") else None
    installed_meta = _fast_read_json_dict(installed_path / "plugin.json") if install_mode != "not_installed" else None
    raw_iv = installed_meta.get("version") if installed_meta else None
    installed_version = raw_iv.strip() if isinstance(raw_iv, str) and raw_iv.strip() else None

    up_to_date = False
    if install_mode in ("junction", "symlink") and install_target:
        target_path = Path(install_target)
        if not target_path.is_absolute():
            target_path = installed_path.parent / target_path
        try:
            same = os.path.normcase(os.path.normpath(str(target_path.resolve()))) == os.path.normcase(
                os.path.normpath(str(plugin_root.resolve()))
            )
        except OSError:
            same = False
        up_to_date = same or (installed_version is not None and installed_version == upstream_version)
    elif install_mode == "copy":
        up_to_date = installed_version is not None and installed_version == upstream_version

    repo_cfg_path: Path | None = None
    for rel in (".ops/fractalpus.json", ".ops/ORG_CONFIG.json"):
        cand = repo_dir / rel
        if cand.is_file():
            repo_cfg_path = cand
            break
    repo_schema_version: str | None = None
    if repo_cfg_path is not None:
        rcfg = _fast_read_json_dict(repo_cfg_path)
        if rcfg is not None:
            raw_sv = rcfg.get("schema_version")
            if raw_sv is not None and str(raw_sv).strip():
                repo_schema_version = str(raw_sv).strip()

    has_legacy_org_config = (repo_dir / ".ops" / "ORG_CONFIG.json").is_file()
    has_local_override = (repo_dir / ".ops" / "fractalpus.local.json").is_file()
    legacy_plugins = _fast_detect_legacy_plugins(plugins_dir)
    role_overrides = _fast_resolve_role_overrides(plugin_root, repo_dir)
    v3_status = read_status(repo_dir)

    info: dict[str, Any] = {
        "plugin_root": str(plugin_root),
        "upstream_version": upstream_version,
        "installed_path": str(installed_path),
        "install_mode": install_mode,
        "install_target": install_target,
        "installed_version": installed_version,
        "up_to_date": up_to_date,
        "role_overrides": role_overrides,
        "repo": {
            "path": str(repo_dir),
            "repo_config_path": str(repo_cfg_path) if repo_cfg_path else None,
            "repo_schema_version": repo_schema_version,
            "has_legacy_org_config": has_legacy_org_config,
            "has_local_override": has_local_override,
        },
        "legacy_plugins": legacy_plugins,
        "status_reader": v3_status,
        "read_ms": v3_status.get("read_ms"),
        "schema_version": v3_status.get("schema_version"),
    }
    if as_json:
        print(json.dumps(info, indent=2))
        return 0

    print(format_dad(v3_status))
    print("Fractalpus Status:")
    print(f"  plugin_root       : {info['plugin_root']}")
    print(f"  upstream_version  : {info['upstream_version']}")
    print(f"  installed_path    : {info['installed_path']}")
    print(f"  install_mode      : {info['install_mode']}")
    if info["install_target"]:
        print(f"  install_target    : {info['install_target']}")
    print(f"  installed_version : {info['installed_version'] or '(none)'}")
    print(f"  up_to_date        : {'yes' if info['up_to_date'] else 'no'}")
    repo = info["repo"]
    print("Repo:")
    print(f"  path              : {repo['path']}")
    print(f"  config_path       : {repo['repo_config_path'] or '(none)'}")
    print(f"  schema_version    : {repo['repo_schema_version'] or '(unspecified)'}")
    print(f"  legacy_org_config : {'yes' if repo['has_legacy_org_config'] else 'no'}")
    print(f"  local_override    : {'yes' if repo['has_local_override'] else 'no'}")
    if legacy_plugins:
        print(f"Legacy / Conflicting Plugins ({len(legacy_plugins)}):")
        for item in legacy_plugins:
            print(f"  - {item['name']} ({item['install_mode']}) - {item['reason']}")
    else:
        print("Legacy / Conflicting Plugins: (none)")
    if role_overrides:
        print("Role overrides:")
        for role, model in role_overrides.items():
            print(f"  {role:18s}-> {model}")
    else:
        print("Role overrides: (none)")
    return 0


def _add_evolve_subparser(parser: argparse.ArgumentParser) -> None:
    import argparse

    subparsers: argparse._SubParsersAction[Any] | None = None
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subparsers = action
            break
    if subparsers is None:
        subparsers = parser.add_subparsers(dest="command")

    if "evolve" in subparsers.choices:
        return

    evolve_parser = subparsers.add_parser(
        "evolve",
        help="Governed self-evolution (propose, shadow-run, prune, status).",
    )
    evolve_sub = evolve_parser.add_subparsers(dest="evolve_command", required=True)

    # propose
    p_propose = evolve_sub.add_parser(
        "propose",
        help="Validate and optionally persist a mutation proposal.",
    )
    p_propose.add_argument("--proposal-file", default=None)
    p_propose.add_argument("--proposal-id", default=None)
    p_propose.add_argument("--target-surface", default=None)
    p_propose.add_argument("--reason", default=None)
    p_propose.add_argument("--expiry-utc", default=None)
    p_propose.add_argument("--max-waves", type=int, default=None)
    p_propose.add_argument("--patch-json", default=None)
    p_propose.add_argument("--rollback-pointer", default=None)
    p_propose.add_argument("--risk-tier", default=None)
    p_propose.add_argument("--created-utc", default=None)
    p_propose.add_argument("--created-wave", type=int, default=0)
    p_propose.add_argument("--tokens-delta", type=int, default=0)
    p_propose.add_argument("--state-dir", default=None)
    p_propose.add_argument("--dry-run", action="store_true")
    p_propose.add_argument("--json", action="store_true")

    # shadow-run
    p_shadow = evolve_sub.add_parser(
        "shadow-run",
        help="Run a paired shadow trial for a mutation proposal.",
    )
    p_shadow.add_argument("--proposal-file", required=True)
    p_shadow.add_argument("--outcomes-file", required=True)
    p_shadow.add_argument("--splits-file", default=None)
    p_shadow.add_argument("--manifest-file", default=None)
    p_shadow.add_argument(
        "--receipt",
        default=None,
        help="Path to verified EvaluationReceipt JSON file required for live promotion.",
    )
    p_shadow.add_argument(
        "--holdout-receipt",
        type=str,
        default=None,
        help="Path to verified HoldoutGateReceipt JSON for live promotion.",
    )
    p_shadow.add_argument(
        "--current-wave",
        type=int,
        default=None,
        help="Authoritative current wave number for wave-expiry checks.",
    )
    p_shadow.add_argument("--alpha", type=float, default=0.05)
    p_shadow.add_argument("--p1", type=float, default=0.75)
    p_shadow.add_argument("--state-dir", default=None)
    p_shadow.add_argument("--dry-run", action="store_true")
    p_shadow.add_argument("--json", action="store_true")

    # prune
    p_prune = evolve_sub.add_parser(
        "prune",
        help="Prune expired or dominated active rules.",
    )
    p_prune.add_argument("--rules-file", default=None)
    p_prune.add_argument("--rule-evals-file", default=None)
    p_prune.add_argument("--full-loss", type=float, default=0.0)
    p_prune.add_argument("--lambda-tokens", type=float, default=0.001)
    p_prune.add_argument("--current-wave", type=int, default=0)
    p_prune.add_argument("--now-utc", default=None)
    p_prune.add_argument("--protected-rule-id", action="append", default=[])
    p_prune.add_argument("--state-dir", default=None)
    p_prune.add_argument("--dry-run", action="store_true")
    p_prune.add_argument("--json", action="store_true")

    # status
    p_status = evolve_sub.add_parser(
        "status",
        help="Read-only status summary of self-evolution state.",
    )
    p_status.add_argument("--state-dir", default=None)
    p_status.add_argument("--current-wave", type=int, default=0)
    p_status.add_argument("--now-utc", default=None)
    p_status.add_argument("--dry-run", action="store_true")
    p_status.add_argument("--json", action="store_true")


def _add_ci_local_subparser(parser: argparse.ArgumentParser) -> None:
    import argparse

    subparsers: argparse._SubParsersAction[Any] | None = None
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subparsers = action
            break
    if subparsers is None:
        subparsers = parser.add_subparsers(dest="command")

    if "ci-local" in subparsers.choices:
        return

    subparsers.add_parser(
        "ci-local",
        help="Run local CI verification gates.",
    )


def _add_elegance_subparser(parser: argparse.ArgumentParser) -> None:
    import argparse

    subparsers: argparse._SubParsersAction[Any] | None = None
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subparsers = action
            break
    if subparsers is None:
        subparsers = parser.add_subparsers(dest="command")

    if "elegance" in subparsers.choices:
        return

    subparsers.add_parser(
        "elegance",
        help="Run AST elegance gate checks.",
    )


def _add_exorcise_subparser(parser: argparse.ArgumentParser) -> None:
    import argparse

    subparsers: argparse._SubParsersAction[Any] | None = None
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subparsers = action
            break
    if subparsers is None:
        subparsers = parser.add_subparsers(dest="command")

    if "exorcise" in subparsers.choices:
        return

    subparsers.add_parser(
        "exorcise",
        help="Run the AI-native brownfield repo exorcism engine.",
    )


def _add_portals_subparser(parser: argparse.ArgumentParser) -> None:
    import argparse

    subparsers: argparse._SubParsersAction[Any] | None = None
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subparsers = action
            break
    if subparsers is None:
        subparsers = parser.add_subparsers(dest="command")

    if "portals" in subparsers.choices:
        return

    portals_parser = subparsers.add_parser(
        "portals",
        help="Think With Portals: live organ graph, dormancy detector, combo synthesizer & skill reflex engine.",
    )
    portals_parser.add_argument("--repo", default=".", help="Repository root path (default: .)")
    portals_parser.add_argument("--ops-dir", default=None, help="Explicit .ops directory path")
    portals_parser.add_argument("--goal", default="", help="Goal context for portal combo synthesis")
    portals_parser.add_argument("--task", default="", help="Task context for autonomic skill reflex selection")
    portals_parser.add_argument("--reflex", action="store_true", help="Emit autonomic skill reflex capsule")
    portals_parser.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON")
    portals_parser.add_argument("--max-combos", type=int, default=8, help="Maximum combos to return")
    portals_parser.add_argument("--stale-hours", type=float, default=72.0, help="Staleness threshold in hours")
    portals_parser.add_argument("--max-chars", type=int, default=1800, help="Max chars for hook_injection_text")
    portals_parser.add_argument("--use-jev", action="store_true", help="Opt into hosted jev-1.16.0 semantic ranking if configured")


def _add_research_swarm_subparser(parser: argparse.ArgumentParser) -> None:
    import argparse

    subparsers: argparse._SubParsersAction[Any] | None = None
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subparsers = action
            break
    if subparsers is None:
        subparsers = parser.add_subparsers(dest="command")

    if "research-swarm" in subparsers.choices:
        return

    subparsers.add_parser(
        "research-swarm",
        help="Run a parallel Ghost Hands browser research swarm to synthesize a Prior-Art Pyramid.",
    )


def _add_hands_subparser(parser: argparse.ArgumentParser) -> None:
    import argparse

    subparsers: argparse._SubParsersAction[Any] | None = None
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subparsers = action
            break
    if subparsers is None:
        subparsers = parser.add_subparsers(dest="command")

    if "hands" in subparsers.choices:
        return

    tier_choices = ["isolated_hdesk", "watchable_vd", "foreground_copilot"]
    hands_parser = subparsers.add_parser(
        "hands",
        help=(
            "Universal Ghost Hands actuation: ANY native OS desktop app/GUI "
            "(mouse+keyboard across Isolated HDESKs, Virtual Desktops 2..N, Co-Pilot) "
            "+ parallel real browsers."
        ),
    )
    hands_sub = hands_parser.add_subparsers(dest="hands_command", required=True)

    # 1. status
    p_status = hands_sub.add_parser(
        "status",
        help=(
            "Probe Universal Desktop readiness (Isolated HDESK, Virtual Desktops 2..N, "
            "Co-Pilot) and dual-mode real browser readiness."
        ),
    )
    p_status.add_argument("--repo", default=".")
    p_status.add_argument("--port", type=int, default=9222)
    p_status.add_argument("--host", default="127.0.0.1")
    p_status.add_argument("--no-cache", action="store_true")
    p_status.add_argument("--no-cdp-probe", action="store_true")
    p_status.add_argument("--json", action="store_true")

    # 2. desktop
    p_desktop = hands_sub.add_parser(
        "desktop",
        help=(
            "Actuate ANY native OS desktop app/GUI/canvas/IDE with real mouse+keyboard "
            "across Isolated HDESKs, Watchable Virtual Desktops 2..N, or Foreground Co-Pilot."
        ),
    )
    p_desktop.add_argument("--app", required=True)
    p_desktop.add_argument("--action", action="append", default=[])
    p_desktop.add_argument("--tier", choices=tier_choices, default="isolated_hdesk")
    p_desktop.add_argument("--copilot-armed", action="store_true")
    p_desktop.add_argument("--dry-run", action="store_true")
    p_desktop.add_argument("--repo", default=".")
    p_desktop.add_argument("--json", action="store_true")

    # 3. act
    p_act = hands_sub.add_parser(
        "act",
        help=(
            "Execute a universal goal across native OS desktop apps/GUIs "
            "and/or hyper-parallel real browser tabs."
        ),
    )
    p_act.add_argument("--goal", required=True)
    p_act.add_argument("--surface", choices=["auto", "desktop", "browser"], default="auto")
    p_act.add_argument("--app", default="")
    p_act.add_argument("--urls", nargs="+", default=None)
    p_act.add_argument("--tier", choices=tier_choices, default="isolated_hdesk")
    p_act.add_argument("--mode", choices=["auto", "attach", "swarm"], default="auto")
    p_act.add_argument("--max-tabs", type=int, default=16)
    p_act.add_argument("--copilot-armed", action="store_true")
    p_act.add_argument("--dry-run", action="store_true")
    p_act.add_argument("--repo", default=".")
    p_act.add_argument("--json", action="store_true")

    # 4. windows
    p_windows = hands_sub.add_parser(
        "windows",
        help="Discover open native OS desktop windows on the selected isolation tier.",
    )
    p_windows.add_argument("--tier", choices=tier_choices, default="isolated_hdesk")
    p_windows.add_argument("--query", default="")
    p_windows.add_argument("--repo", default=".")
    p_windows.add_argument("--json", action="store_true")

    # 5. capture
    p_capture = hands_sub.add_parser(
        "capture",
        help="Capture a native OS desktop window or surface on the selected tier.",
    )
    p_capture.add_argument("--app", default="")
    p_capture.add_argument("--hwnd", default="")
    p_capture.add_argument("--tier", choices=tier_choices, default="isolated_hdesk")
    p_capture.add_argument("--out", default="")
    p_capture.add_argument("--repo", default=".")
    p_capture.add_argument("--json", action="store_true")

    # 6. browse
    p_browse = hands_sub.add_parser(
        "browse",
        help="Drive hyper-parallel real browser tabs in attach or swarm mode.",
    )
    p_browse.add_argument("--urls", nargs="+", default=None)
    p_browse.add_argument("--query", default="")
    p_browse.add_argument("--max-tabs", type=int, default=16)
    p_browse.add_argument("--mode", choices=["auto", "attach", "swarm"], default="auto")
    p_browse.add_argument("--dry-run", action="store_true")
    p_browse.add_argument("--repo", default=".")
    p_browse.add_argument("--json", action="store_true")

    # 7. attach
    p_attach = hands_sub.add_parser(
        "attach",
        help="Probe or guide live Chrome/Edge CDP browser attachment.",
    )
    p_attach.add_argument("--port", type=int, default=9222)
    p_attach.add_argument("--host", default="127.0.0.1")
    p_attach.add_argument("--repo", default=".")
    p_attach.add_argument("--json", action="store_true")

    # 8. policy
    p_policy = hands_sub.add_parser(
        "policy",
        help="Evaluate universal Ghost Hands Tier A/B and kill-switch policy.",
    )
    p_policy.add_argument("--action", required=True)
    p_policy.add_argument("--target", default="")
    p_policy.add_argument("--surface", choices=["universal", "desktop", "browser"], default="universal")
    p_policy.add_argument("--tier", choices=tier_choices, default="isolated_hdesk")
    p_policy.add_argument("--copilot-armed", action="store_true")
    p_policy.add_argument("--repo", default=".")
    p_policy.add_argument("--json", action="store_true")


def _load_hands_bootstrap() -> Any:
    existing = sys.modules.get("fractalpus.cul.autonomic_bootstrap")
    if existing is not None:
        return existing
    spec_name = "_gh4_autonomic_bootstrap"
    cached = sys.modules.get(spec_name)
    if cached is not None:
        return cached
    try:
        import importlib.util
        from pathlib import Path

        mod_path = Path(__file__).resolve().parent / "cul" / "autonomic_bootstrap.py"
        if mod_path.is_file():
            spec = importlib.util.spec_from_file_location(spec_name, str(mod_path))
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                if spec.name not in sys.modules:
                    sys.modules[spec.name] = mod
                try:
                    spec.loader.exec_module(mod)
                except Exception:
                    sys.modules.pop(spec.name, None)
                    raise
                return mod
    except Exception:
        pass
    try:
        from fractalpus.cul import autonomic_bootstrap

        return autonomic_bootstrap
    except Exception:
        pass
    try:
        cli_mod = _get_cli_mod()
        loader = getattr(cli_mod, "_load_autonomic_bootstrap", None)
        return loader() if callable(loader) else None
    except Exception:
        return None


def _parse_hands_status_fast_args(
    rest: list[str],
) -> tuple[str, int, str, bool, bool, bool] | None:
    """Parse `fractalpus hands status` flags without importing argparse.

    Returns ``(repo_arg, port, host, no_cache, no_cdp_probe, as_json)`` or
    ``None`` to fall back to argparse (e.g. for ``-h``/``--help`` or invalid tokens).
    """
    repo_arg = "."
    port = 9222
    host = "127.0.0.1"
    no_cache = False
    no_cdp_probe = False
    as_json = False
    i = 0
    n = len(rest)
    while i < n:
        tok = rest[i]
        if tok in ("-h", "--help"):
            return None
        if tok == "--no-cache":
            no_cache = True
            i += 1
        elif tok == "--no-cdp-probe":
            no_cdp_probe = True
            i += 1
        elif tok == "--json":
            as_json = True
            i += 1
        elif tok == "--repo":
            if i + 1 >= n:
                return None
            repo_arg = rest[i + 1]
            i += 2
        elif tok.startswith("--repo="):
            repo_arg = tok[len("--repo=") :]
            i += 1
        elif tok == "--host":
            if i + 1 >= n:
                return None
            host = rest[i + 1]
            i += 2
        elif tok.startswith("--host="):
            host = tok[len("--host=") :]
            i += 1
        elif tok == "--port":
            if i + 1 >= n:
                return None
            try:
                port = int(rest[i + 1])
            except ValueError:
                return None
            i += 2
        elif tok.startswith("--port="):
            try:
                port = int(tok[len("--port=") :])
            except ValueError:
                return None
            i += 1
        else:
            return None
    return (repo_arg, port, host, no_cache, no_cdp_probe, as_json)


def _hands_is_policy_paused_or_blocked(payload: dict[str, Any]) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get("kill_switch_engaged"):
        return True
    if payload.get("paused_tier_b"):
        return True
    if payload.get("requires_human_handoff"):
        return True
    paused_count = payload.get("paused_tier_b_count")
    if isinstance(paused_count, int) and not isinstance(paused_count, bool) and paused_count > 0:
        return True
    handoffs = payload.get("handoffs")
    if handoffs:
        return True
    policy = payload.get("policy")
    if isinstance(policy, dict):
        if policy.get("kill_switch_engaged"):
            return True
        if policy.get("requires_human_handoff"):
            return True
        if str(policy.get("tier") or "").upper() in ("BLOCKED", "TIER_B"):
            return True
        if policy.get("allowed") is False:
            return True
    return False


def _hands_exit_code(subcmd: str, payload: dict[str, Any]) -> int:
    if subcmd in ("status", "policy", "attach"):
        return 0
    if subcmd in ("desktop", "act", "windows", "capture", "browse"):
        if isinstance(payload, dict) and payload.get("ok") is True:
            return 0
        if isinstance(payload, dict) and _hands_is_policy_paused_or_blocked(payload):
            return 2
        return 1
    return 0 if (isinstance(payload, dict) and payload.get("ok") is True) else 1


def _hands_pick(sources: list[dict[str, Any]], *keys: str, default: Any = None) -> Any:
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key in keys:
            if key in src and src[key] is not None:
                return src[key]
    return default


def _hands_fmt_val(value: Any) -> str:
    if value is None:
        return "(none)"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, dict):
        if "available" in value:
            state = "available" if value.get("available") else "unavailable"
            detail = value.get("path") or value.get("reason") or value.get("mode") or ""
            return f"{state} ({detail})" if detail else state
        if "ready" in value:
            state = "ready" if value.get("ready") else "not ready"
            detail = value.get("reason") or value.get("mode") or value.get("description") or ""
            return f"{state} ({detail})" if detail else state
        if "enabled" in value:
            state = "enabled" if value.get("enabled") else "disabled"
            detail = value.get("reason") or value.get("mode") or ""
            return f"{state} ({detail})" if detail else state
        parts = [f"{k}={v}" for k, v in value.items() if v is not None]
        return ", ".join(parts) if parts else "(empty)"
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value) if value else "(none)"
    return str(value)


def _format_hands_human(subcmd: str, payload: dict[str, Any]) -> str:
    data = payload if isinstance(payload, dict) else {"value": payload}
    lines: list[str] = []

    if subcmd == "status":
        lines.append("Ghost Hands Status (Universal Desktop + Dual-Mode Real Browser):")
        hint = _hands_pick([data], "readiness_hint", "hint", "summary")
        if hint:
            lines.append(f"  readiness_hint    : {hint}")

        # 1. Universal Desktop Matrix FIRST
        desktop = data.get("desktop") if isinstance(data.get("desktop"), dict) else {}
        if not desktop and isinstance(data.get("universal_desktop"), dict):
            desktop = data["universal_desktop"]
        d_sources = [desktop, data]
        def _fmt_bin(
            sources: list[dict[str, Any]],
            obj_key: str,
            avail_keys: tuple[str, ...],
            path_key: str,
        ) -> str:
            obj_val = _hands_pick(sources, obj_key)
            if isinstance(obj_val, dict):
                return _hands_fmt_val(obj_val)
            avail = obj_val if obj_val is not None else _hands_pick(sources, *avail_keys)
            path = _hands_pick(sources, path_key)
            if isinstance(avail, bool):
                if avail and path:
                    return f"yes ({path})"
                return "yes" if avail else "no"
            if path:
                return str(path)
            return _hands_fmt_val(avail)

        cul_cli_str = _fmt_bin(d_sources, "cul_cli", ("cul_cli_available",), "cul_cli_path")
        culd_str = _fmt_bin(d_sources, "culd", ("culd_available", "culd_running"), "culd_path")
        native_backend = _hands_pick(
            d_sources,
            "native_backend_available",
            "native_backend",
            "backend_available",
            "backend",
        )
        platform_val = _hands_pick(d_sources, "platform", "os")
        tiers_raw = _hands_pick(d_sources, "tiers", "desktop_tiers")
        tiers_dict = tiers_raw if isinstance(tiers_raw, dict) else {}
        tiers_seq = tiers_raw if isinstance(tiers_raw, (list, tuple, set)) else None
        lines.append("Universal Desktop Matrix (native OS apps/GUIs/canvas/IDEs via mouse+keyboard):")
        lines.append(f"  cul_cli           : {cul_cli_str}")
        lines.append(f"  culd              : {culd_str}")
        lines.append(f"  native_backend    : {_hands_fmt_val(native_backend)}")
        lines.append(f"  platform          : {_hands_fmt_val(platform_val)}")
        tier_labels = (
            ("isolated_hdesk", "Isolated HDESK"),
            ("watchable_vd", "Watchable Virtual Desktops 2..N"),
            ("foreground_copilot", "Foreground Co-Pilot"),
        )
        for tier_key, tier_label in tier_labels:
            if tiers_seq is not None:
                tier_val: Any = "available" if tier_key in tiers_seq else "unavailable"
            elif tier_key in tiers_dict:
                tier_val = tiers_dict.get(tier_key)
            else:
                tier_val = _hands_pick(d_sources, tier_key)
            lines.append(f"  tier {tier_label:31s}: {_hands_fmt_val(tier_val)}")

        # 2. Dual-Mode Real Browser
        browser = data.get("browser") if isinstance(data.get("browser"), dict) else {}
        if not browser and isinstance(data.get("real_browser"), dict):
            browser = data["real_browser"]
        b_sources = [browser, data]
        binary_path = _hands_pick(b_sources, "binary_path", "binary_name", "binary")
        cdp_live = _hands_pick(b_sources, "cdp_live")
        cdp_endpoint = _hands_pick(b_sources, "cdp_endpoint", "endpoint")
        if not cdp_endpoint:
            cdp_host = _hands_pick(b_sources, "cdp_host", "host")
            cdp_port = _hands_pick(b_sources, "cdp_port", "port")
            if cdp_host and cdp_port:
                cdp_endpoint = f"http://{cdp_host}:{cdp_port}"
        profile_dir = _hands_pick(b_sources, "persistent_profile_dir", "profile_dir")
        attach_hint = _hands_pick(b_sources, "attach_launch_hint", "launch_shortcut")
        lines.append("Dual-Mode Real Browser:")
        lines.append(f"  binary            : {_hands_fmt_val(binary_path)}")
        lines.append(f"  cdp_endpoint      : {_hands_fmt_val(cdp_endpoint)}")
        lines.append(f"  cdp_live          : {_hands_fmt_val(cdp_live)}")
        lines.append(f"  profile_dir       : {_hands_fmt_val(profile_dir)}")
        if attach_hint:
            lines.append(f"  attach_launch_hint: {attach_hint}")

        # 3. Ghost Hands Modules
        modules = _hands_pick([data], "modules", "ghost_hands_modules")
        lines.append("Ghost Hands Modules:")
        if isinstance(modules, dict) and modules:
            for mod_name, mod_state in modules.items():
                lines.append(f"  {mod_name:24s}: {_hands_fmt_val(mod_state)}")
        elif isinstance(modules, (list, tuple)) and modules:
            for item in modules:
                lines.append(f"  - {_hands_fmt_val(item)}")
        else:
            lines.append("  (none reported)")

        # 4. Kill-Switch & Tier A/B Policy
        authority = data.get("authority") if isinstance(data.get("authority"), dict) else {}
        policy = data.get("policy") if isinstance(data.get("policy"), dict) else {}
        if not policy and isinstance(data.get("safety"), dict):
            policy = data["safety"]
        p_sources = [s for s in (authority, policy, data) if s]
        kill_switch = _hands_pick(p_sources, "kill_switch_engaged", "kill_switch")
        kill_switch_path = _hands_pick(p_sources, "kill_switch_path")
        autonomic_default = _hands_pick(p_sources, "autonomic_default")
        tier_a = _hands_pick(p_sources, "tier_a_summary", "tier_a", "tier_a_enabled", "tier_a_policy")
        tier_b = _hands_pick(p_sources, "tier_b_summary", "tier_b", "tier_b_mode", "tier_b_policy", "paused_tier_b")
        lines.append("Policy & Kill-Switch:")
        lines.append(f"  kill_switch       : {_hands_fmt_val(kill_switch)}")
        if kill_switch_path is not None and kill_switch_path != "":
            lines.append(f"  kill_switch_path  : {_hands_fmt_val(kill_switch_path)}")
        if autonomic_default is not None:
            lines.append(f"  autonomic_default : {_hands_fmt_val(autonomic_default)}")
        if tier_a is not None and tier_a != "":
            lines.append(f"  tier_a            : {_hands_fmt_val(tier_a)}")
        if tier_b is not None and tier_b != "":
            lines.append(f"  tier_b            : {_hands_fmt_val(tier_b)}")

        # 5. Probe timing / cache
        probe_ms = _hands_pick([data], "probe_ms")
        cache_state = _hands_pick([data], "cache_hit", "from_cache", "cached")
        cache_suffix = ""
        if cache_state is not None:
            cache_suffix = " (cached)" if cache_state else " (fresh)"
        if probe_ms is not None:
            lines.append(f"Probe: {probe_ms} ms{cache_suffix}")
        elif cache_suffix:
            lines.append(f"Probe:{cache_suffix}")
        return "\n".join(lines)

    if subcmd == "attach":
        lines.append("Ghost Hands Browser Attach:")
        cdp_live = data.get("cdp_live")
        endpoint = _hands_pick([data], "cdp_endpoint", "endpoint")
        if not endpoint:
            host = data.get("host") or data.get("cdp_host")
            port = data.get("port") or data.get("cdp_port")
            if host and port:
                endpoint = f"http://{host}:{port}"
        ws_url = _hands_pick([data], "ws_debugger_url", "webSocketDebuggerUrl")
        version = _hands_pick([data], "browser_version", "version")
        profile_dir = _hands_pick([data], "persistent_profile_dir", "profile_dir")
        launch_shortcut = _hands_pick([data], "launch_shortcut", "attach_launch_hint")
        if cdp_live or ws_url or data.get("attached") is True:
            lines.append("  status            : connected")
            if endpoint:
                lines.append(f"  cdp_endpoint      : {endpoint}")
            if version is not None:
                lines.append(f"  version           : {_hands_fmt_val(version)}")
            if profile_dir:
                lines.append(f"  profile_dir       : {profile_dir}")
            if ws_url:
                lines.append(f"  ws_debugger_url   : {ws_url}")
        else:
            lines.append("  status            : not attached")
            if endpoint:
                lines.append(f"  cdp_endpoint      : {endpoint}")
            if profile_dir:
                lines.append(f"  profile_dir       : {profile_dir}")
            if launch_shortcut:
                lines.append(f"  launch_shortcut   : {launch_shortcut}")
            msg = _hands_pick([data], "guidance", "message", "reason", "hint")
            if msg:
                lines.append(f"  hint              : {msg}")
        return "\n".join(lines)

    if subcmd == "policy":
        lines.append("Ghost Hands Policy Decision:")
        for label, key in (
            ("tier", "tier"),
            ("allowed", "allowed"),
            ("human_handoff", "requires_human_handoff"),
            ("rule_id", "rule_id"),
            ("reason", "reason"),
            ("handoff_hint", "handoff_hint"),
        ):
            if key in data and data[key] not in (None, ""):
                lines.append(f"  {label:18s}: {_hands_fmt_val(data[key])}")
        if data.get("kill_switch_engaged"):
            lines.append("  kill_switch       : engaged")
        return "\n".join(lines)

    # desktop, act, windows, capture, browse
    if data.get("ok") is True:
        status_word = "OK"
    elif _hands_is_policy_paused_or_blocked(data):
        status_word = "PAUSED/BLOCKED"
    else:
        status_word = "FAILED"
    lines.append(f"Ghost Hands {subcmd.title()}: {status_word}")

    for label, keys in (
        ("surface", ("resolved_surface", "surface")),
        ("backend", ("backend",)),
        ("tier", ("desktop_tier", "tier")),
        ("app", ("app",)),
        ("goal", ("goal",)),
        ("mode", ("mode",)),
        ("dry_run", ("dry_run",)),
        ("query", ("query",)),
        ("out_path", ("out_path", "path")),
        ("hwnd", ("hwnd",)),
        ("summary", ("summary", "message")),
        ("error", ("error",)),
        ("reason", ("reason",)),
    ):
        val = _hands_pick([data], *keys)
        if val is not None and val != "":
            lines.append(f"  {label:18s}: {_hands_fmt_val(val)}")

    if subcmd == "capture" and data.get("captured") not in (None, ""):
        lines.append(f"  captured          : {_hands_fmt_val(data['captured'])}")

    if subcmd == "windows":
        windows = data.get("windows")
        if isinstance(windows, list):
            lines.append(f"  window_count      : {len(windows)}")
            for win in windows[:20]:
                if isinstance(win, dict):
                    w_title = win.get("title") or win.get("name") or "(untitled)"
                    w_hwnd = win.get("hwnd") or win.get("id") or ""
                    w_app = win.get("app") or win.get("process") or ""
                    meta = ", ".join(str(x) for x in (w_hwnd, w_app) if x)
                    lines.append(f"  - {w_title} ({meta})" if meta else f"  - {w_title}")
                else:
                    lines.append(f"  - {win}")

    if subcmd == "browse":
        tabs = data.get("tabs")
        if isinstance(tabs, list):
            lines.append(f"  tab_count         : {len(tabs)}")
        elif data.get("tab_count") is not None:
            lines.append(f"  tab_count         : {data['tab_count']}")
        urls = data.get("urls")
        if isinstance(urls, list) and urls:
            lines.append(f"  urls              : {len(urls)}")

    if subcmd in ("desktop", "act"):
        for list_key, label in (("actions", "action_count"), ("steps", "step_count"), ("results", "result_count")):
            seq = data.get(list_key)
            if isinstance(seq, list):
                lines.append(f"  {label:18s}: {len(seq)}")

    policy = data.get("policy") if isinstance(data.get("policy"), dict) else {}
    if policy:
        p_tier = policy.get("tier")
        p_allowed = policy.get("allowed")
        p_rule = policy.get("rule_id")
        p_reason = policy.get("reason")
        p_hint = policy.get("handoff_hint")
        parts = []
        if p_tier is not None:
            parts.append(f"tier={p_tier}")
        if p_allowed is not None:
            parts.append(f"allowed={_hands_fmt_val(p_allowed)}")
        if p_rule:
            parts.append(f"rule={p_rule}")
        if parts:
            lines.append(f"  policy            : {', '.join(parts)}")
        if p_reason:
            lines.append(f"  policy_reason     : {p_reason}")
        if p_hint:
            lines.append(f"  handoff_hint      : {p_hint}")

    if data.get("requires_human_handoff"):
        lines.append("  human_handoff     : required")
    paused_count = data.get("paused_tier_b_count")
    if isinstance(paused_count, int) and not isinstance(paused_count, bool) and paused_count > 0:
        lines.append(f"  paused_tier_b     : {paused_count}")
    elif data.get("paused_tier_b"):
        lines.append(f"  paused_tier_b     : {_hands_fmt_val(data['paused_tier_b'])}")
    handoffs = data.get("handoffs")
    if isinstance(handoffs, list) and handoffs:
        lines.append(f"  handoffs          : {len(handoffs)}")
        for h in handoffs[:5]:
            lines.append(f"  - {_hands_fmt_val(h)}")
    guidance = _hands_pick([data], "handoff_hint", "guidance", "next_step", "hint")
    if guidance and (not policy or guidance != policy.get("handoff_hint")):
        lines.append(f"  guidance          : {guidance}")

    return "\n".join(lines)


def _handle_hands_status_fast(
    repo_arg: str,
    port: int,
    host: str,
    no_cache: bool,
    no_cdp_probe: bool,
    as_json: bool,
) -> int:
    import json

    ab = _load_hands_bootstrap()
    if ab is None:
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "autonomic_bootstrap_unavailable",
                        "message": "Ghost Hands autonomic_bootstrap module is unavailable.",
                    },
                    indent=2,
                )
            )
        else:
            print(
                "error: Ghost Hands autonomic_bootstrap module is unavailable.",
                file=sys.stderr,
            )
        return 1
    payload = ab.probe_ghost_hands_readiness(
        repo_root=repo_arg,
        use_cache=not no_cache,
        cdp_host=host,
        cdp_port=port,
        probe_cdp_socket=not no_cdp_probe,
    )
    if as_json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(_format_hands_human("status", payload))
    return 0


def _handle_hands(args: argparse.Namespace) -> int:
    import json

    as_json = bool(getattr(args, "json", False))
    subcmd = str(getattr(args, "hands_command", "") or "")
    ab = _load_hands_bootstrap()
    if ab is None:
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "autonomic_bootstrap_unavailable",
                        "message": "Ghost Hands autonomic_bootstrap module is unavailable.",
                    },
                    indent=2,
                )
            )
        else:
            print(
                "error: Ghost Hands autonomic_bootstrap module is unavailable.",
                file=sys.stderr,
            )
        return 1

    if subcmd == "status":
        payload = ab.probe_ghost_hands_readiness(
            repo_root=args.repo,
            use_cache=not args.no_cache,
            cdp_host=args.host,
            cdp_port=args.port,
            probe_cdp_socket=not args.no_cdp_probe,
        )
    elif subcmd == "desktop":
        payload = ab.dispatch_hands_desktop(
            app=args.app,
            actions=args.action or None,
            desktop_tier=args.tier,
            repo_root=args.repo,
            dry_run=args.dry_run,
            copilot_armed=args.copilot_armed,
        )
    elif subcmd == "act":
        payload = ab.dispatch_hands_act(
            goal=args.goal,
            surface=args.surface,
            app=args.app,
            urls=args.urls,
            desktop_tier=args.tier,
            mode=args.mode,
            max_tabs=args.max_tabs,
            repo_root=args.repo,
            dry_run=args.dry_run,
            copilot_armed=args.copilot_armed,
        )
    elif subcmd == "windows":
        payload = ab.discover_desktop_windows(
            repo_root=args.repo,
            desktop_tier=args.tier,
            query=args.query,
        )
    elif subcmd == "capture":
        payload = ab.capture_desktop_surface(
            repo_root=args.repo,
            app=args.app,
            hwnd=args.hwnd,
            desktop_tier=args.tier,
            out_path=args.out,
        )
    elif subcmd == "browse":
        payload = ab.dispatch_hands_browse(
            urls=args.urls,
            query=args.query,
            max_tabs=args.max_tabs,
            mode=args.mode,
            repo_root=args.repo,
            dry_run=args.dry_run,
        )
    elif subcmd == "attach":
        payload = ab.dispatch_hands_attach(
            port=args.port,
            host=args.host,
            repo_root=args.repo,
        )
    elif subcmd == "policy":
        payload = ab.evaluate_hands_policy(
            action=args.action,
            target=args.target,
            surface=args.surface,
            desktop_tier=args.tier,
            repo_root=args.repo,
            context={"copilot_armed": bool(args.copilot_armed)},
        )
    else:
        err_payload = {
            "ok": False,
            "error": "unknown_hands_command",
            "message": f"Unknown hands subcommand: {subcmd}",
        }
        if as_json:
            print(json.dumps(err_payload, indent=2))
        else:
            print(f"error: Unknown hands subcommand: {subcmd}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(_format_hands_human(subcmd, payload))
    return _hands_exit_code(subcmd, payload)


def build_parser() -> argparse.ArgumentParser:
    parser = _get_cli_mod().build_parser()
    _add_evolve_subparser(parser)
    _add_ci_local_subparser(parser)
    _add_elegance_subparser(parser)
    _add_hands_subparser(parser)
    _add_portals_subparser(parser)
    _add_research_swarm_subparser(parser)
    try:
        from fractalpus.commands.domain_router import enrich_domain_subparsers

        enrich_domain_subparsers(parser)
    except ImportError:
        pass
    return parser


def _to_jsonable(obj: Any) -> Any:
    from dataclasses import asdict, is_dataclass
    from pathlib import Path

    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, Path):
        return str(obj)
    if is_dataclass(obj) and not isinstance(obj, type):
        return _to_jsonable(asdict(obj))
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _to_jsonable(obj.to_dict())
    if isinstance(obj, dict):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_to_jsonable(v) for v in obj]
    return str(obj)


def _emit_json(payload: dict[str, Any]) -> None:
    import json

    print(json.dumps(_to_jsonable(payload), indent=2, sort_keys=True))


def _load_json(path_str: str) -> Any:
    import json
    from pathlib import Path

    return json.loads(Path(path_str).read_text(encoding="utf-8"))


def _count_json_or_jsonl(path: Path) -> int:
    import json

    if not path.exists() or not path.is_file():
        return 0
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return 0
    if path.suffix == ".jsonl":
        return sum(1 for line in text.splitlines() if line.strip())
    data = json.loads(text)
    if isinstance(data, (list, dict)):
        return len(data)
    return 0


def _build_proposal_dict(args: argparse.Namespace) -> dict[str, Any]:
    proposal: dict[str, Any] = {}
    if args.proposal_file:
        loaded = _load_json(args.proposal_file)
        if not isinstance(loaded, dict):
            raise ValueError("Proposal file must contain a JSON object.")
        proposal.update(loaded)

    field_map = {
        "proposal_id": args.proposal_id,
        "target_surface": args.target_surface,
        "reason": args.reason,
        "expiry_utc": args.expiry_utc,
        "max_waves": args.max_waves,
        "rollback_pointer": args.rollback_pointer,
        "risk_tier": args.risk_tier,
        "created_utc": args.created_utc,
    }
    for key, val in field_map.items():
        if val is not None:
            proposal[key] = val

    if args.patch_json is not None:
        import json

        proposal["diff_or_patch"] = json.loads(args.patch_json)
    if args.created_wave != 0 or "created_wave" not in proposal:
        proposal["created_wave"] = args.created_wave
    if args.tokens_delta != 0 or "tokens_delta" not in proposal:
        proposal["tokens_delta"] = args.tokens_delta

    return proposal


def _handle_evolve(args: argparse.Namespace) -> int:
    from dataclasses import asdict, is_dataclass
    import json
    from pathlib import Path

    as_json = bool(getattr(args, "json", False))
    dry_run = bool(getattr(args, "dry_run", False))
    cmd = getattr(args, "evolve_command", None)

    try:
        from fractalpus.rsi import lineage as ee

        if cmd == "propose":
            proposal = _build_proposal_dict(args)
            validated = ee.validate_mutation_proposal(proposal)
            proposal_dict = (
                validated.to_dict()
                if hasattr(validated, "to_dict")
                else asdict(validated)
                if is_dataclass(validated) and not isinstance(validated, type)
                else dict(validated)
                if isinstance(validated, dict)
                else proposal
            )
            proposal_id = str(
                proposal_dict.get("proposal_id")
                or getattr(validated, "proposal_id", "")
                or args.proposal_id
                or ""
            )
            saved_path: str | None = None
            if not dry_run and args.state_dir:
                proposals_dir = Path(args.state_dir) / "proposals"
                proposals_dir.mkdir(parents=True, exist_ok=True)
                out_path = proposals_dir / f"{proposal_id}.json"
                out_path.write_text(
                    json.dumps(_to_jsonable(proposal_dict), indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                saved_path = str(out_path)

            payload = {
                "ok": True,
                "command": "evolve propose",
                "dry_run": dry_run,
                "proposal_id": proposal_id,
                "saved_path": saved_path,
                "proposal": proposal_dict,
            }
            if as_json:
                _emit_json(payload)
            else:
                state_msg = f" saved={saved_path}" if saved_path else ""
                print(f"propose ok proposal_id={proposal_id} dry_run={dry_run}{state_msg}")
            return 0

        if cmd == "shadow-run":
            proposal = _load_json(args.proposal_file)
            raw_outcomes = _load_json(args.outcomes_file)
            if not isinstance(raw_outcomes, list):
                raise ValueError("Outcomes file must contain a JSON list.")
            outcomes = [
                ee.PairedTaskOutcome.from_dict(item) if isinstance(item, dict) else item
                for item in raw_outcomes
            ]
            if not args.splits_file:
                raise ValueError("--splits-file is required for shadow-run.")
            split_spec = ee.HeldOutSplitSpec.from_dict(_load_json(args.splits_file))
            evaluator_manifest = (
                ee.EvaluatorManifest.load_json(args.manifest_file)
                if args.manifest_file
                else None
            )
            eval_receipt = (
                ee.load_evaluation_receipt(args.receipt)
                if args.receipt
                else None
            )
            current_wave: int | None = args.current_wave
            if current_wave is None and args.state_dir:
                active_rules_path = Path(args.state_dir) / "active_rules.json"
                if active_rules_path.exists() and active_rules_path.is_file():
                    active_rules_data = _load_json(str(active_rules_path))
                    if isinstance(active_rules_data, dict):
                        raw_wave = active_rules_data.get("current_wave")
                        if isinstance(raw_wave, int) and not isinstance(raw_wave, bool):
                            current_wave = raw_wave

            result = ee.run_paired_shadow_trial(
                proposal=proposal,
                outcomes=outcomes,
                split_spec=split_spec,
                evaluator_manifest=evaluator_manifest,
                eval_receipt=eval_receipt,
                current_wave=current_wave,
                negative_ledger=ee.NegativeResultLedger(args.state_dir) if args.state_dir else None,
                alpha=args.alpha,
                p1=args.p1,
            )
            result_dict = _to_jsonable(result)
            verdict = result.verdict
            action_taken: str | None = None
            if not dry_run and args.state_dir:
                if verdict == "promote":
                    if evaluator_manifest is None or eval_receipt is None:
                        raise ValueError(
                            "Live promotion requires both --manifest-file and a verified --receipt."
                        )
                    if not args.holdout_receipt:
                        raise ValueError("Live promotion requires --holdout-receipt.")
                    holdout_receipt = _load_json(args.holdout_receipt)
                    ee.promote_winner(
                        state_dir=args.state_dir,
                        proposal=proposal,
                        trial_receipt=result,
                        current_wave=current_wave,
                        holdout_receipt=holdout_receipt,
                    )
                    action_taken = "promote"
                elif verdict == "reject":
                    ledger = ee.NegativeResultLedger(args.state_dir)
                    ledger.record_negative(
                        proposal_id=result.proposal_id,
                        proposal_digest=result.proposal_digest,
                        reasons=result.reasons,
                        trial_id=result.trial_id,
                        trial_digest=result.trial_digest,
                        behavioral_digest=ee.compute_behavioral_digest(proposal),
                    )
                    action_taken = "record_negative"

            payload = {
                "ok": True,
                "command": "evolve shadow-run",
                "dry_run": dry_run,
                "verdict": verdict,
                "decision": verdict,
                "action_taken": action_taken,
                "result": result_dict,
            }
            if as_json:
                _emit_json(payload)
            else:
                print(f"shadow-run verdict={verdict} dry_run={dry_run} action={action_taken}")
            return 0

        if cmd == "prune":
            rules: dict[str, Any] = {}
            if args.rules_file:
                loaded_rules = _load_json(args.rules_file)
                if not isinstance(loaded_rules, dict):
                    raise ValueError("Rules file must contain a JSON object.")
                rules = loaded_rules
            elif args.state_dir:
                active_path = Path(args.state_dir) / "active_rules.json"
                if active_path.exists():
                    loaded_rules = _load_json(str(active_path))
                    if isinstance(loaded_rules, dict):
                        inner = loaded_rules.get("rules")
                        rules = inner if isinstance(inner, dict) else loaded_rules

            rule_evals: list[Any] = []
            if args.rule_evals_file:
                raw_evals = _load_json(args.rule_evals_file)
                if not isinstance(raw_evals, list):
                    raise ValueError("Rule evals file must contain a JSON list.")
                rule_evals = [
                    ee.RuleEval(**item) if isinstance(item, dict) else item
                    for item in raw_evals
                ]

            prune_result = ee.run_auto_prune(
                active_rules=rules,
                rule_evals=rule_evals,
                full_loss=args.full_loss,
                lambda_tokens=args.lambda_tokens,
                current_wave=args.current_wave,
                now_utc=args.now_utc,
                protected_rule_ids=set(args.protected_rule_id or []),
                dry_run=dry_run,
                state_dir=args.state_dir,
            )
            payload = {
                "ok": True,
                "command": "evolve prune",
                "dry_run": dry_run,
                "result": _to_jsonable(prune_result),
            }
            if as_json:
                _emit_json(payload)
            else:
                print(f"prune ok dry_run={dry_run}")
            return 0

        if cmd == "status":
            state_dir_str = args.state_dir
            active_rules_count = 0
            expired_count = 0
            negative_ledger_count = 0
            promotion_count = 0
            quarantined_count = 0

            if state_dir_str:
                sdir = Path(state_dir_str)
                if sdir.exists() and sdir.is_dir():
                    active_path = sdir / "active_rules.json"
                    has_quarantined_key = False
                    if active_path.exists():
                        active_data = _load_json(str(active_path))
                        rules_map: dict[str, Any] = {}
                        if isinstance(active_data, dict):
                            inner_rules = active_data.get("rules")
                            if isinstance(inner_rules, dict):
                                rules_map = inner_rules
                                inner_q = active_data.get("quarantined")
                                if isinstance(inner_q, (dict, list)):
                                    quarantined_count = len(inner_q)
                                    has_quarantined_key = True
                            else:
                                rules_map = active_data
                            active_rules_count = len(rules_map)
                            for rule in rules_map.values():
                                if not isinstance(rule, dict):
                                    continue
                                is_exp = False
                                if args.now_utc:
                                    expiry = rule.get("expiry_utc")
                                    if isinstance(expiry, str) and expiry and expiry <= args.now_utc:
                                        is_exp = True
                                if not is_exp and args.current_wave:
                                    max_w = rule.get("max_waves")
                                    created_w = rule.get("created_wave", 0)
                                    if (
                                        isinstance(max_w, int)
                                        and isinstance(created_w, int)
                                        and args.current_wave >= created_w + max_w
                                    ):
                                        is_exp = True
                                if is_exp:
                                    expired_count += 1
                        elif isinstance(active_data, list):
                            active_rules_count = len(active_data)

                    negative_ledger_count = _count_json_or_jsonl(sdir / "negative_ledger.jsonl")
                    if negative_ledger_count == 0:
                        negative_ledger_count = _count_json_or_jsonl(sdir / "negative_ledger.json")

                    promo_jsonl = sdir / "promotions.jsonl"
                    if promo_jsonl.exists() and promo_jsonl.is_file():
                        promo_lines = [
                            ln.strip()
                            for ln in promo_jsonl.read_text(encoding="utf-8").splitlines()
                            if ln.strip()
                        ]
                        tagged = 0
                        promote_hits = 0
                        for ln in promo_lines:
                            rec = json.loads(ln)
                            if isinstance(rec, dict) and "event_type" in rec:
                                tagged += 1
                                if rec.get("event_type") == "promote":
                                    promote_hits += 1
                        promotion_count = promote_hits if tagged > 0 else len(promo_lines)
                    else:
                        promotion_count = _count_json_or_jsonl(sdir / "promotions.json")

                    if not has_quarantined_key:
                        quarantined_count = _count_json_or_jsonl(sdir / "prune_receipts.jsonl")
                        if quarantined_count == 0:
                            quarantined_count = _count_json_or_jsonl(sdir / "quarantine.jsonl")
                        if quarantined_count == 0:
                            quarantined_count = _count_json_or_jsonl(sdir / "quarantine.json")

            payload = {
                "active_rules_count": active_rules_count,
                "expired_count": expired_count,
                "negative_ledger_count": negative_ledger_count,
                "promotion_count": promotion_count,
                "quarantined_count": quarantined_count,
                "state_dir": state_dir_str,
                "dry_run": dry_run,
            }
            if as_json:
                _emit_json(payload)
            else:
                print(
                    f"status active={active_rules_count} expired={expired_count} "
                    f"negative={negative_ledger_count} promoted={promotion_count} "
                    f"quarantined={quarantined_count} dry_run={dry_run}"
                )
            return 0

        raise ValueError(f"Unknown evolve command: {cmd}")
    except Exception as exc:
        err_payload = {
            "ok": False,
            "error": type(exc).__name__,
            "message": str(exc),
        }
        if as_json:
            _emit_json(err_payload)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


def _dispatch_bus_fast(bus_args: list[str]) -> int | None:
    """Lazy fast-path for lightweight ``fractalpus bus`` help, validation, and dry-run.

    Avoids eagerly loading ``scripts/org_bus.py`` and heavy optional subsystems
    (sqlite3/BudgetLedger, stigmergic bridge, auto-transmission, arena, etc.)
    for ``bus retire --help``, ``bus status --help``, ``bus retire`` flag
    validation errors, and ``bus retire --dry-run`` on explicit CIDs.
    Returns ``None`` to fall back to the full ``org_bus`` dispatcher.
    """
    if not bus_args:
        return None
    subcmd = bus_args[0]
    if subcmd not in ("retire", "status"):
        return None

    # Honor monkeypatches when org_bus or fractalpus_cli is already active in-process.
    if (
        "scripts.org_bus" in sys.modules
        or "org_bus" in sys.modules
        or "scripts.fractalpus_cli" in sys.modules
        or "fractalpus_cli" in sys.modules
    ):
        return None

    has_help = any(tok in ("-h", "--help") for tok in bus_args)

    if subcmd == "status":
        if not has_help:
            return None
        import argparse
        import types

        from fractalpus.bus.status import register_status_commands

        class _FastManifestAction(argparse.Action):
            def __call__(self, parser, namespace, values, option_string=None):
                cur = getattr(namespace, self.dest, None)
                if not cur:
                    setattr(namespace, self.dest, values)
                elif isinstance(cur, list):
                    cur.append(values)
                else:
                    setattr(namespace, self.dest, [cur, values])

        ap = argparse.ArgumentParser(prog="fractalpus bus", allow_abbrev=False)
        sub = ap.add_subparsers(dest="cmd")
        stub = types.SimpleNamespace(_ManifestCompatAction=_FastManifestAction)
        register_status_commands(sub, org_bus_mod=stub)
        try:
            ap.parse_args(bus_args)
        except SystemExit as exc:
            return int(exc.code) if isinstance(exc.code, int) else (0 if not exc.code else 2)
        return 0

    # subcmd == "retire"
    import argparse
    import json

    from fractalpus.bus.retire import (
        _should_skip_auto_reap,
        execute_batch_retire,
        register_retire_commands,
        resolve_retire_targets,
    )

    ap = argparse.ArgumentParser(prog="fractalpus bus", allow_abbrev=False)
    sub = ap.add_subparsers(dest="cmd")
    register_retire_commands(sub)
    try:
        parsed = ap.parse_args(bus_args)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else (0 if not exc.code else 2)

    target = resolve_retire_targets(parsed)
    if not target.get("ok"):
        err_payload: dict[str, Any] = {"error": target["error"]}
        if target.get("conflicting_flags"):
            err_payload["conflicting_flags"] = target["conflicting_flags"]
        print(json.dumps(err_payload), file=sys.stderr, flush=True)
        return 2

    if not bool(getattr(parsed, "dry_run", False)):
        return None

    mode = target["mode"]
    archive_flag = bool(getattr(parsed, "archive", True))
    raw_recursive = getattr(parsed, "recursive", None)
    recursive_flag = True if raw_recursive is None else bool(raw_recursive)

    if mode == "single":
        print(
            json.dumps(
                {
                    "conversation_id": target["conversation_id"],
                    "dry_run": True,
                    "planned_archive": archive_flag,
                    "planned_recursive": recursive_flag,
                }
            ),
            flush=True,
        )
        return 0

    if mode == "batch":
        payload, rc = execute_batch_retire(
            target["cids"],
            retire_one_fn=lambda _cid: {},
            archive=archive_flag,
            recursive=recursive_flag,
            dry_run=True,
            skip_auto_reap=_should_skip_auto_reap(parsed),
            skip_worktree_cleanup=bool(getattr(parsed, "no_worktree_cleanup", False)),
        )
        print(json.dumps(payload), flush=True)
        return rc

    return None


def _normalize_fast_exit_code(code: Any) -> int:
    if code is None:
        return 0
    if isinstance(code, bool):
        return 0 if code else 1
    if isinstance(code, int):
        return code
    return 1


def _dispatch_board_fast(forwarded: list[str]) -> int | None:
    """Lazy direct fast-path for ``fractalpus board`` without loading ``fractalpus_cli``."""
    if "scripts.fractalpus_cli" in sys.modules or "fractalpus_cli" in sys.modules:
        return None
    try:
        from ._paths import load_plugin_script

        mod = load_plugin_script("gh_board")
    except ImportError:
        return None
    main_fn = getattr(mod, "main", None)
    if not callable(main_fn):
        return None
    prev_argv = sys.argv
    sys.argv = ["fractalpus board", *forwarded]
    try:
        return _normalize_fast_exit_code(main_fn(forwarded))
    except SystemExit as exc:
        return _normalize_fast_exit_code(exc.code)
    finally:
        sys.argv = prev_argv


_DIRECT_CELL_FAST_MODULES: dict[str, str] = {
    "autopilot": "fractalpus.commands.autopilot_cmd",
    "do": "fractalpus.commands.do_cmd",
    "projects": "fractalpus.commands.projects_cmd",
}


def _dispatch_command_cell_fast(
    module_name: str,
    effective_argv: list[str],
    enrich_domain_subparsers: Any,
) -> int | None:
    """Lazy direct fast-path for cellular commands exposing ``register_parser``."""
    import argparse
    import importlib

    try:
        mod = importlib.import_module(module_name)
    except ImportError:
        return None
    register_fn = getattr(mod, "register_parser", None)
    if not callable(register_fn):
        return None
    root = argparse.ArgumentParser(prog="fractalpus")
    sub = root.add_subparsers(dest="command")
    register_fn(sub)
    if callable(enrich_domain_subparsers):
        enrich_domain_subparsers(root)
    args = root.parse_args(effective_argv)
    func = getattr(args, "func", None)
    if not callable(func):
        return None
    return int(func(args))


def main(argv: list[str] | None = None) -> int:
    effective_argv = list(sys.argv[1:] if argv is None else argv)

    if effective_argv in (["--version"], ["-V"]):
        from ._paths import get_plugin_root

        print(f"fractalpus {_fast_get_plugin_version(get_plugin_root().resolve())}")
        return 0

    from .cli_native_portal import try_native_cli_hotpath

    native_rc = try_native_cli_hotpath(effective_argv)
    if native_rc is not None:
        return int(native_rc)

    domain_resolved = False
    try:
        from fractalpus.commands.domain_router import (
            dispatch_stack_profile,
            enrich_domain_subparsers,
            format_root_help,
            is_root_help_request,
            maybe_emit_deprecation_hint,
            resolve_domain_argv,
        )
    except ImportError:
        dispatch_stack_profile = None
        enrich_domain_subparsers = None
        format_root_help = None
        is_root_help_request = None
        maybe_emit_deprecation_hint = None
        resolve_domain_argv = None

    if callable(is_root_help_request) and callable(format_root_help):
        is_help, show_all = is_root_help_request(effective_argv)
        if is_help:
            try:
                sys.stdout.write(format_root_help(show_all=show_all))
                sys.stdout.flush()
            except BrokenPipeError:
                return 0
            return 0

    if callable(resolve_domain_argv):
        effective_argv, legacy_hint = resolve_domain_argv(effective_argv)
        domain_resolved = True
        if callable(maybe_emit_deprecation_hint):
            maybe_emit_deprecation_hint(legacy_hint)

    if effective_argv and effective_argv[0] == "stack-profile" and callable(dispatch_stack_profile):
        return int(dispatch_stack_profile(effective_argv[1:]))

    if effective_argv and effective_argv[0] == "status":
        parsed_status = _parse_status_fast_args(effective_argv[1:])
        if parsed_status is not None:
            return _handle_status_fast(*parsed_status)
    if effective_argv and effective_argv[0] == "bus":
        fast_bus_rc = _dispatch_bus_fast(effective_argv[1:])
        if fast_bus_rc is not None:
            return int(fast_bus_rc)
        from fractalpus.commands.bus_cmd import _dispatch_bus

        return int(_dispatch_bus(effective_argv[1:]))
    if effective_argv and effective_argv[0] == "board":
        fast_board_rc = _dispatch_board_fast(effective_argv[1:])
        if fast_board_rc is not None:
            return int(fast_board_rc)
    if effective_argv and effective_argv[0] in _DIRECT_CELL_FAST_MODULES:
        fast_cell_rc = _dispatch_command_cell_fast(
            _DIRECT_CELL_FAST_MODULES[effective_argv[0]],
            effective_argv,
            enrich_domain_subparsers,
        )
        if fast_cell_rc is not None:
            return int(fast_cell_rc)
    if effective_argv and effective_argv[0] == "hands":
        if len(effective_argv) >= 2 and effective_argv[1] == "status":
            parsed_hands_status = _parse_hands_status_fast_args(effective_argv[2:])
            if parsed_hands_status is not None:
                return _handle_hands_status_fast(*parsed_hands_status)
        import argparse

        hands_root = argparse.ArgumentParser(prog="fractalpus")
        _add_hands_subparser(hands_root)
        if callable(enrich_domain_subparsers):
            enrich_domain_subparsers(hands_root)
        args = hands_root.parse_args(effective_argv)
        return _handle_hands(args)
    if effective_argv and effective_argv[0] == "doctor":
        import argparse

        from fractalpus.commands.doctor_cmd import register_parser as _register_doctor_parser

        doc_root = argparse.ArgumentParser(prog="fractalpus")
        doc_sub = doc_root.add_subparsers(dest="command")
        _register_doctor_parser(doc_sub)
        if callable(enrich_domain_subparsers):
            enrich_domain_subparsers(doc_root)
        args = doc_root.parse_args(effective_argv)
        return int(args.func(args))
    if effective_argv and effective_argv[0] == "capabilities":
        import argparse

        from fractalpus.commands.cli_cells.doctor_caps_cell import (
            register_parser as _register_caps_parser,
        )

        caps_root = argparse.ArgumentParser(prog="fractalpus")
        caps_sub = caps_root.add_subparsers(dest="command")
        _register_caps_parser(caps_sub)
        if callable(enrich_domain_subparsers):
            enrich_domain_subparsers(caps_root)
        args = caps_root.parse_args(effective_argv)
        return int(args.func(args))
    if effective_argv and effective_argv[0] == "doctrine":
        import argparse

        from fractalpus.commands.doctrine_cmd import register_parser as _register_doctrine_parser

        doctrine_root = argparse.ArgumentParser(prog="fractalpus")
        doctrine_sub = doctrine_root.add_subparsers(dest="command")
        _register_doctrine_parser(doctrine_sub)
        if callable(enrich_domain_subparsers):
            enrich_domain_subparsers(doctrine_root)
        args = doctrine_root.parse_args(effective_argv)
        return int(args.func(args))
    if effective_argv and effective_argv[0] == "evolve":
        import argparse

        evolve_root = argparse.ArgumentParser(prog="fractalpus")
        _add_evolve_subparser(evolve_root)
        if callable(enrich_domain_subparsers):
            enrich_domain_subparsers(evolve_root)
        args = evolve_root.parse_args(effective_argv)
        return _handle_evolve(args)
    if effective_argv and effective_argv[0] == "ci-local":
        from fractalpus import ci_local

        return int(ci_local.main(effective_argv[1:]))
    if effective_argv and effective_argv[0] == "elegance":
        from fractalpus import elegance_gate

        return int(elegance_gate.main(effective_argv[1:]))
    if effective_argv and effective_argv[0] == "exorcise":
        from fractalpus import exorcist

        return int(exorcist.main(effective_argv[1:]))
    if effective_argv and effective_argv[0] == "portals":
        import importlib

        portal_composer = importlib.import_module("fractalpus.portal_composer")

        return int(portal_composer.main(effective_argv[1:]))
    if effective_argv and effective_argv[0] == "research-swarm":
        from fractalpus import research_swarm

        return int(research_swarm.main(effective_argv[1:]))
    if effective_argv and effective_argv[0] == "capsules":
        import argparse

        from .invention_synthesizer import CapsuleArchive

        cap_parser = argparse.ArgumentParser(prog="fractalpus capsules")
        cap_parser.add_argument("--store-dir", default=".ops/capsules")
        cap_parser.add_argument("--repo-id", default="Fractalpus")
        args = cap_parser.parse_args(effective_argv[1:])
        archive = CapsuleArchive(args.store_dir, args.repo_id)
        for cap in archive.list_capsules():
            print(f"{cap.capsule_id} {cap.name} {cap.sha256[:12]}")
        return 0
    if effective_argv and effective_argv[0] == "stigmergy":
        import argparse
        from dataclasses import asdict
        import json

        from .pheromones import PheromoneBlackboard, run_self_test

        stig_parser = argparse.ArgumentParser(prog="fractalpus stigmergy")
        stig_sub = stig_parser.add_subparsers(dest="stig_command", required=True)
        stig_sub.add_parser("self-test", help="Run pheromones self-test.")
        p_sense = stig_sub.add_parser("sense", help="Sense pheromone signal for a key.")
        p_sense.add_argument("key")
        p_sense.add_argument("--store-dir", default=".ops/pheromones")
        p_sense.add_argument("--repo-id", default="Fractalpus")
        args = stig_parser.parse_args(effective_argv[1:])
        if args.stig_command == "self-test":
            print(json.dumps(run_self_test(), sort_keys=True))
            return 0
        if args.stig_command == "sense":
            bb = PheromoneBlackboard(args.store_dir, args.repo_id)
            sig = bb.sense(args.key)
            print(json.dumps(asdict(sig), sort_keys=True))
            return 0
        return 2
    cli_mod = _get_cli_mod()
    if domain_resolved:
        try:
            return int(cli_mod.main(effective_argv, _domain_resolved=True))
        except TypeError:
            return int(cli_mod.main(effective_argv))
    return int(cli_mod.main(effective_argv))


def __getattr__(name: str) -> Any:
    if name.startswith("__") and name.endswith("__"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    cli_mod = _get_cli_mod()
    if name == "_cli_mod":
        return cli_mod
    return getattr(cli_mod, name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(dir(_get_cli_mod())))


if __name__ == "__main__":
    raise SystemExit(main())
