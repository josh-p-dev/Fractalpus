"""CLI entry point for Fractalpus (`fractalpus = fractalpus.cli:main`)."""
from __future__ import annotations

import sys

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


def build_parser() -> argparse.ArgumentParser:
    parser = _get_cli_mod().build_parser()
    _add_evolve_subparser(parser)
    _add_ci_local_subparser(parser)
    _add_elegance_subparser(parser)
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


def main(argv: list[str] | None = None) -> int:
    effective_argv = sys.argv[1:] if argv is None else argv
    if effective_argv and effective_argv[0] == "status":
        parsed_status = _parse_status_fast_args(effective_argv[1:])
        if parsed_status is not None:
            return _handle_status_fast(*parsed_status)
    if effective_argv and effective_argv[0] == "evolve":
        parser = build_parser()
        args = parser.parse_args(effective_argv)
        return _handle_evolve(args)
    if effective_argv and effective_argv[0] == "ci-local":
        from fractalpus import ci_local

        return int(ci_local.main(effective_argv[1:]))
    if effective_argv and effective_argv[0] == "elegance":
        from fractalpus import elegance_gate

        return int(elegance_gate.main(effective_argv[1:]))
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
    return int(_get_cli_mod().main(argv))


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
