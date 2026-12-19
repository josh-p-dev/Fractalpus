"""Fractalpus CLI — zero-dependency setup, project adapter, and single-file model-tier editor.

Commands:
  fractalpus init <repo_dir>       Stamp .ops/fractalpus.json, MISSION.json, CURRENT.md, AGENTS.md, and optional .codex/ hooks.
  fractalpus install               Link or copy Fractalpus into the Antigravity plugins directory (Windows/macOS/Linux).
  fractalpus models show           Display effective model tiers and banned models.
  fractalpus models set [flags]    Atomically update model tiers and/or banned models in ONE command.
  fractalpus preset <name|--list>  List or apply a preset config from examples/.
  fractalpus doctor                Validate config, git, gh CLI, hooks, and repo state.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

# Default fallback config used only if fractalpus.config.json is absent.
_FALLBACK_DEFAULT_CONFIG: dict[str, Any] = {
    "schema_version": "1.0",
    "org_name": "Fractalpus",
    "models": {
        "l0": "gemini-4-neon-high",
        "l1": "gemini-4-neon-medium",
        "l2": "gemini-helium-high",
        "worker": "gemini-helium-medium",
        "subagent": "gemini-helium-medium",
        "peer_sniper": "gpt-6.3-astra",
        "peer_sniper_effort": "high",
        "allowed_l0_models": ["gemini-4-neon-high"],
        "allowed_child_models": [
            "gemini-4-neon-medium",
            "gemini-4-neon-low",
            "gemini-helium-high",
            "gemini-helium-medium",
            "gemini-helium-low",
        ],
        "allowed_peer_sniper_models": ["gpt-6.3-astra"],
        "aliases": {},
    },
    "banned_models": {
        "universal_substrings": [],
        "child_only_substrings": [],
    },
    "shift_budgets": {
        "yellow_steps": 160,
        "red_steps": 280,
        "yellow_age_hours": 4.0,
        "red_age_hours": 8.0,
        "yellow_transcript_mb": 4.0,
        "red_transcript_mb": 10.0,
        "pcp_rotation_compactions": 2,
        "red_compactions": 4,
        "max_pcp_chars": 8192,
        "max_single_pin_chars": 400,
        "max_pins_block_chars": 1600,
        "max_current_chars": 4096,
    },
    "paths": {
        "worktree_root": "",
        "ops_runtime_dir": "",
        "current_state_path": ".ops/CURRENT.md",
        "shifts_dir": "",
    },
    "interactive_defaults": {
        "level": "l0",
        "role": "coordinator",
    },
    "github": {
        "repo": "",
        "enforce_issue_binding": True,
        "require_sub_issues_per_wave": True,
        "labels": {
            "status": ["status:ready", "status:in-progress", "status:in-review", "status:blocked"],
            "level": ["level:l0", "level:l1", "level:l2"],
            "priority": ["priority:p0", "priority:p1", "priority:p2"],
            "type": ["type:epic", "type:feature", "type:bug", "type:hygiene"],
        },
        "peer_swarms": [],
    },
    "safety_rails": {
        "forbidden_path_patterns": [],
        "max_staged_blob_mb": 50,
        "block_force_push": True,
        "block_no_verify": True,
        "block_direct_main_push": True,
        "block_rm_rf_worktree": True,
        "block_kill_by_name": True,
    },
    "topology": {
        "fanout_law": {
            "L0": "org_bus:L1",
            "L1": "org_bus:L2",
            "L2": "swarm:worker",
        },
        "enforce_topology_hook": True,
        "forbid_direct_code_edits_at": ["L0", "L1"],
        "allowed_coordinator_edit_globs": [
            ".ops/**",
            "**/SHIFT_HANDOFF.*",
            "**/deliverable.md",
            "**/DONE.json",
            "**/*_brief.md",
        ],
        "max_parallel_l1": 8,
        "max_parallel_l2_per_l1": 6,
        "max_workers_per_l2": 5,
    },
    "antigravity_project_id": "",
}

_MODEL_KEY_MAP = {
    "l0": "l0",
    "l1": "l1",
    "l2": "l2",
    "worker": "worker",
    "subagent": "subagent",
    "peer_sniper": "peer_sniper",
}


def find_plugin_root() -> Path:
    """Locate the Fractalpus plugin/repo root directory."""
    env_root = os.environ.get("FRACTALPUS_ROOT", "").strip()
    if env_root:
        cand = Path(env_root).expanduser().resolve()
        if cand.is_dir():
            return cand
    # scripts/fractalpus_cli.py -> plugin root is parent of scripts/
    return Path(__file__).resolve().parent.parent


def _read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}, got {type(data).__name__}")
    return data


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _try_load_config_module(
    repo_dir: Path | None = None, config_path: Path | None = None
) -> dict[str, Any] | None:
    """Use scripts/config_loader.py when available so CLI stays 100% in sync with runtime."""
    plugin_root = find_plugin_root()
    scripts_dir = str(plugin_root / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        import config_loader  # type: ignore[import-not-found]
    except Exception:
        return None
    fn = getattr(config_loader, "load_config", None)
    if not callable(fn):
        return None
    try:
        return fn(
            cwd=repo_dir,
            plugin_root=plugin_root,
            explicit_config_path=config_path,
        )
    except Exception:
        return None


def _load_base_config(plugin_root: Path) -> dict[str, Any]:
    cfg_path = plugin_root / "fractalpus.config.json"
    if cfg_path.is_file():
        return _deep_merge(_FALLBACK_DEFAULT_CONFIG, _read_json(cfg_path))
    return dict(_FALLBACK_DEFAULT_CONFIG)


def _resolve_target_config_path(
    *, config_arg: str | None, repo_arg: str | None, create_if_missing: bool = False
) -> Path:
    if config_arg:
        return Path(config_arg).expanduser().resolve()
    repo_dir = Path(repo_arg).expanduser().resolve() if repo_arg else Path.cwd().resolve()
    for name in (".ops/fractalpus.json", ".ops/ORG_CONFIG.json"):
        cand = repo_dir / name
        if cand.is_file():
            return cand
    if repo_arg or create_if_missing:
        return repo_dir / ".ops" / "fractalpus.json"
    return find_plugin_root() / "fractalpus.config.json"


def _load_effective_config(repo_dir: Path | None = None, config_path: Path | None = None) -> dict[str, Any]:
    plugin_root = find_plugin_root()
    loaded = _try_load_config_module(repo_dir=repo_dir, config_path=config_path)
    if isinstance(loaded, dict):
        return loaded
    cfg = _load_base_config(plugin_root)
    user_cfg = Path.home() / ".config" / "fractalpus" / "config.json"
    if user_cfg.is_file():
        cfg = _deep_merge(cfg, _read_json(user_cfg))
    if repo_dir is not None:
        for name in (".ops/ORG_CONFIG.json", ".ops/fractalpus.json"):
            p = repo_dir / name
            if p.is_file():
                cfg = _deep_merge(cfg, _read_json(p))
    if config_path is not None and config_path.is_file():
        cfg = _deep_merge(cfg, _read_json(config_path))
    return cfg


def _get_models_dict(cfg: dict[str, Any]) -> dict[str, str]:
    raw = cfg.get("models")
    if isinstance(raw, dict):
        return {k: str(v) for k, v in raw.items() if isinstance(v, str)}
    alt = cfg.get("model_tiers")
    if isinstance(alt, dict):
        return {k: str(v) for k, v in alt.items() if isinstance(v, str)}
    return {k: str(v) for k, v in _FALLBACK_DEFAULT_CONFIG["models"].items() if isinstance(v, str)}


def _get_banned_list(cfg: dict[str, Any]) -> list[str]:
    bm = cfg.get("banned_models")
    if isinstance(bm, dict):
        return [str(s) for s in (bm.get("universal_substrings") or []) if str(s).strip()]
    if isinstance(bm, list):
        return [str(s) for s in bm if str(s).strip()]
    return []


def _render_template(template_text: str, values: dict[str, str]) -> str:
    out = template_text
    for key, val in values.items():
        out = out.replace(f"{{{{{key}}}}}", val)
    return out


def _detect_github_repo(repo_dir: Path) -> str:
    """Return `owner/repo` strictly if `origin` points at GitHub, else empty string."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        url = proc.stdout.strip()
        if not url or "github.com" not in url.lower():
            return ""
        if url.endswith(".git"):
            url = url[:-4]
        if url.startswith("git@") and ":" in url:
            slug = url.split(":", 1)[1].strip("/")
        elif "github.com/" in url.lower():
            idx = url.lower().index("github.com/") + len("github.com/")
            slug = url[idx:].strip("/")
        else:
            return ""
        parts = [p for p in slug.split("/") if p]
        if len(parts) >= 2:
            return f"{parts[0]}/{parts[1]}"
    except Exception:
        pass
    return ""


def _detect_repo_slug(repo_dir: Path) -> str:
    detected = _detect_github_repo(repo_dir)
    if detected:
        return detected
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        url = proc.stdout.strip()
        if url:
            if url.endswith(".git"):
                url = url[:-4]
            if ":" in url and not url.startswith(("http://", "https://")):
                return url.split(":", 1)[1].strip("/")
            parts = url.rstrip("/").split("/")
            if len(parts) >= 2:
                return f"{parts[-2]}/{parts[-1]}"
    except Exception:
        pass
    return f"owner/{repo_dir.name}"


def _list_presets(plugin_root: Path) -> list[Path]:
    examples_dir = plugin_root / "examples"
    if not examples_dir.is_dir():
        return []
    return sorted(p for p in examples_dir.glob("*.json") if p.is_file())


def _resolve_preset_path(plugin_root: Path, name: str) -> Path:
    examples_dir = plugin_root / "examples"
    direct = Path(name).expanduser()
    if direct.is_file():
        return direct.resolve()
    candidates = [
        examples_dir / name,
        examples_dir / f"{name}.json",
        examples_dir / f"preset-{name}.json",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    available = [p.stem for p in _list_presets(plugin_root)]
    raise FileNotFoundError(
        f"Preset {name!r} not found in {examples_dir}. Available: {', '.join(available) or '(none)'}"
    )


def _apply_preset_to_path(preset_path: Path, target_path: Path) -> dict[str, Any]:
    plugin_root = find_plugin_root()
    preset_data = _read_json(preset_path)
    base = _read_json(target_path) if target_path.is_file() else _load_base_config(plugin_root)
    merged = _deep_merge(base, preset_data)
    _atomic_write_json(target_path, merged)
    return merged


def _default_plugins_dir() -> Path:
    return Path.home() / ".gemini" / "config" / "plugins" / "fractalpus"


def cmd_init(args: argparse.Namespace) -> int:
    plugin_root = find_plugin_root()
    templates_dir = plugin_root / "templates"
    repo_dir = Path(args.repo_dir).expanduser().resolve()
    repo_dir.mkdir(parents=True, exist_ok=True)
    ops_dir = repo_dir / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    # 1. .ops/fractalpus.json
    cfg_target = ops_dir / "fractalpus.json"
    if args.preset:
        preset_path = _resolve_preset_path(plugin_root, args.preset)
        cfg = _deep_merge(_load_base_config(plugin_root), _read_json(preset_path))
    else:
        cfg = _load_base_config(plugin_root)

    gh_section = cfg.get("github")
    if not isinstance(gh_section, dict):
        gh_section = dict(_FALLBACK_DEFAULT_CONFIG["github"])
    if not str(gh_section.get("repo") or "").strip():
        gh_section["repo"] = _detect_github_repo(repo_dir)
    cfg["github"] = gh_section

    if args.force or not cfg_target.is_file():
        _atomic_write_json(cfg_target, cfg)
        print(f"wrote {cfg_target}")
    else:
        cfg = _deep_merge(cfg, _read_json(cfg_target))
        print(f"kept  {cfg_target} (use --force to overwrite)")

    models = _get_models_dict(cfg)
    now_iso = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    project_name = args.project or repo_dir.name
    repo_slug = _detect_repo_slug(repo_dir)
    mission_text = args.mission or f"Ship reliable, tested progress in {project_name} with Fractalpus."

    tmpl_vars = {
        "PROJECT_NAME": project_name,
        "REPO_SLUG": repo_slug,
        "SCOPE_REPO": str(repo_dir).replace("\\", "\\\\"),
        "MISSION_TEXT": mission_text,
        "CREATED_AT": now_iso,
        "MODEL_L0": models.get("l0", _FALLBACK_DEFAULT_CONFIG["models"]["l0"]),
        "MODEL_L1": models.get("l1", _FALLBACK_DEFAULT_CONFIG["models"]["l1"]),
        "MODEL_L2": models.get("l2", _FALLBACK_DEFAULT_CONFIG["models"]["l2"]),
        "MODEL_WORKER": models.get("worker", _FALLBACK_DEFAULT_CONFIG["models"]["worker"]),
    }

    # 2. .ops/MISSION.json, .ops/CURRENT.md, AGENTS.md
    outputs = [
        (templates_dir / "MISSION.json.tmpl", ops_dir / "MISSION.json", args.force),
        (templates_dir / "CURRENT.md.tmpl", ops_dir / "CURRENT.md", args.force),
        (templates_dir / "AGENTS.project.md.tmpl", repo_dir / "AGENTS.md", args.force),
    ]
    for src, dst, overwrite in outputs:
        if not src.is_file():
            print(f"warn: missing template {src}", file=sys.stderr)
            continue
        if overwrite or not dst.is_file():
            rendered = _render_template(src.read_text(encoding="utf-8"), tmpl_vars)
            _atomic_write_text(dst, rendered)
            print(f"wrote {dst}")
        else:
            print(f"kept  {dst} (use --force to overwrite)")

    # 3. Optional .codex/ hooks
    if args.codex_hooks:
        codex_dir = repo_dir / ".codex"
        codex_dir.mkdir(parents=True, exist_ok=True)
        hook_pairs = [
            (templates_dir / "codex_hooks.json", codex_dir / "hooks.json"),
            (templates_dir / "codex_run_hook.py", codex_dir / "run_hook.py"),
        ]
        for src, dst in hook_pairs:
            if not src.is_file():
                print(f"warn: missing codex template {src}", file=sys.stderr)
                continue
            if args.force or not dst.is_file():
                _atomic_write_text(dst, src.read_text(encoding="utf-8"))
                print(f"wrote {dst}")
            else:
                print(f"kept  {dst} (use --force to overwrite)")

    print(f"Fractalpus initialized in {repo_dir}")
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    src = find_plugin_root().resolve()
    dst = Path(args.target).expanduser().resolve() if args.target else _default_plugins_dir()
    dst.parent.mkdir(parents=True, exist_ok=True)

    if dst.exists() or dst.is_symlink():
        if not args.force:
            print(f"error: target already exists: {dst} (use --force to replace)", file=sys.stderr)
            return 1
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        else:
            shutil.rmtree(dst)

    mode = args.mode
    if mode == "symlink":
        try:
            os.symlink(str(src), str(dst), target_is_directory=True)
            print(f"symlinked {dst} -> {src}")
            return 0
        except OSError as exc:
            print(f"warn: symlink failed ({exc}); falling back to copy", file=sys.stderr)
            mode = "copy"

    ignore = shutil.ignore_patterns(".git", "__pycache__", "*.pyc", ".pytest_cache", ".venv", "*.egg-info")
    shutil.copytree(src, dst, ignore=ignore)
    print(f"copied {src} -> {dst}")
    return 0


def cmd_models_show(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    cfg_path = Path(args.config).expanduser().resolve() if args.config else None
    cfg = _load_effective_config(repo_dir=repo_dir, config_path=cfg_path)
    models = _get_models_dict(cfg)
    banned = _get_banned_list(cfg)
    if args.json:
        print(json.dumps({"models": models, "banned_models": cfg.get("banned_models", {})}, indent=2))
        return 0
    print("Effective Fractalpus model tiers:")
    for tier, model in models.items():
        print(f"  {tier:18s}: {model}")
    print(f"  {'banned':18s}: {', '.join(banned) if banned else '(none)'}")
    return 0


def cmd_models_set(args: argparse.Namespace) -> int:
    target = _resolve_target_config_path(
        config_arg=args.config,
        repo_arg=args.repo,
        create_if_missing=bool(args.repo or args.config),
    )
    plugin_root = find_plugin_root()
    if target.is_file():
        cfg = _read_json(target)
    else:
        cfg = _load_base_config(plugin_root)

    models_key = "models" if isinstance(cfg.get("models"), dict) or "model_tiers" not in cfg else "model_tiers"
    models = dict(cfg.get(models_key) or {})

    changed = False
    for cli_attr, cfg_key in _MODEL_KEY_MAP.items():
        val = getattr(args, cli_attr, None)
        if val is not None:
            models[cfg_key] = val.strip()
            changed = True
    cfg[models_key] = models

    bm_raw = cfg.get("banned_models")
    if args.clear_bans:
        if isinstance(bm_raw, dict):
            bm_new = dict(bm_raw)
            bm_new["universal_substrings"] = []
            cfg["banned_models"] = bm_new
        else:
            cfg["banned_models"] = {"universal_substrings": [], "child_only_substrings": []}
        changed = True
    if args.ban:
        new_bans: list[str] = []
        for entry in args.ban:
            for item in entry.split(","):
                cleaned = item.strip()
                if cleaned and cleaned not in new_bans:
                    new_bans.append(cleaned)
        if isinstance(bm_raw, dict):
            bm_new = dict(bm_raw)
            bm_new["universal_substrings"] = new_bans
            cfg["banned_models"] = bm_new
        else:
            cfg["banned_models"] = {"universal_substrings": new_bans, "child_only_substrings": []}
        changed = True

    if not changed:
        print(
            "error: specify at least one tier flag (--l0/--l1/--l2/--worker/--subagent/--peer-sniper) or --ban/--clear-bans",
            file=sys.stderr,
        )
        return 2

    _atomic_write_json(target, cfg)
    print(f"updated {target}")
    for tier, model in cfg[models_key].items():
        if isinstance(model, str):
            print(f"  {tier:18s}: {model}")
    banned = _get_banned_list(cfg)
    print(f"  {'banned':18s}: {', '.join(banned) if banned else '(none)'}")
    return 0


def cmd_preset(args: argparse.Namespace) -> int:
    plugin_root = find_plugin_root()
    if args.list or not args.name:
        presets = _list_presets(plugin_root)
        if not presets:
            print(f"No presets found in {plugin_root / 'examples'}")
            return 0
        print("Available presets:")
        for p in presets:
            label = p.stem
            if label.startswith("preset-"):
                short = label[len("preset-") :]
                print(f"  - {short} ({p.name})")
            else:
                print(f"  - {label} ({p.name})")
        return 0

    preset_path = _resolve_preset_path(plugin_root, args.name)
    target = _resolve_target_config_path(
        config_arg=args.config,
        repo_arg=args.repo,
        create_if_missing=bool(args.repo or args.config),
    )
    merged = _apply_preset_to_path(preset_path, target)
    print(f"applied preset {preset_path.name} -> {target}")
    models = _get_models_dict(merged)
    for tier, model in models.items():
        print(f"  {tier:12s}: {model}")
    return 0


def _run_tool_version(cmd: list[str]) -> tuple[bool, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
        if proc.returncode == 0:
            line = (proc.stdout or proc.stderr).strip().splitlines()[0]
            return True, line
        return False, f"exit {proc.returncode}"
    except FileNotFoundError:
        return False, "not found in PATH"
    except Exception as exc:
        return False, str(exc)


def cmd_doctor(args: argparse.Namespace) -> int:
    plugin_root = find_plugin_root()
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    checks: list[dict[str, str]] = []

    def add_check(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    # 1. Plugin config
    plugin_cfg_path = plugin_root / "fractalpus.config.json"
    if plugin_cfg_path.is_file():
        try:
            cfg = _read_json(plugin_cfg_path)
            models = _get_models_dict(cfg)
            missing = [k for k in ("l0", "l1", "l2", "worker") if not models.get(k)]
            if missing:
                add_check("plugin_config", "FAIL", f"missing model tiers: {', '.join(missing)}")
            else:
                add_check("plugin_config", "PASS", f"valid ({plugin_cfg_path})")
        except Exception as exc:
            add_check("plugin_config", "FAIL", f"invalid JSON: {exc}")
    else:
        add_check("plugin_config", "WARN", f"not found at {plugin_cfg_path}")

    # 2. Repo config (if present)
    repo_cfg_path = None
    for rel in (".ops/fractalpus.json", ".ops/ORG_CONFIG.json"):
        cand = repo_dir / rel
        if cand.is_file():
            repo_cfg_path = cand
            break
    if repo_cfg_path:
        try:
            rcfg = _read_json(repo_cfg_path)
            _get_models_dict(rcfg)
            add_check("repo_config", "PASS", f"valid ({repo_cfg_path})")
        except Exception as exc:
            add_check("repo_config", "FAIL", f"invalid JSON in {repo_cfg_path}: {exc}")
    else:
        add_check("repo_config", "WARN", f"no .ops/fractalpus.json in {repo_dir}")

    # 3. git
    ok_git, git_info = _run_tool_version(["git", "--version"])
    add_check("git", "PASS" if ok_git else "FAIL", git_info)

    # 4. gh CLI
    ok_gh, gh_info = _run_tool_version(["gh", "--version"])
    add_check("gh", "PASS" if ok_gh else "WARN", gh_info)

    # 5. Hooks manifest & scripts
    hooks_json = plugin_root / "hooks.json"
    hooks_raw_text = ""
    if hooks_json.is_file():
        try:
            _read_json(hooks_json)
            hooks_raw_text = hooks_json.read_text(encoding="utf-8")
            add_check("hooks_json", "PASS", f"valid ({hooks_json})")
        except Exception as exc:
            add_check("hooks_json", "FAIL", f"invalid JSON: {exc}")
    else:
        add_check("hooks_json", "WARN", f"not found at {hooks_json}")

    # 5b. Topology config
    try:
        eff_cfg = _load_effective_config(repo_dir=repo_dir)
        topo = eff_cfg.get("topology")
        topo_errors: list[str] = []
        if not isinstance(topo, dict):
            topo_errors.append("missing or non-object 'topology'")
        else:
            if not isinstance(topo.get("fanout_law"), dict):
                topo_errors.append("fanout_law must be an object")
            if not isinstance(topo.get("enforce_topology_hook"), bool):
                topo_errors.append("enforce_topology_hook must be a boolean")
            if not isinstance(topo.get("forbid_direct_code_edits_at"), list):
                topo_errors.append("forbid_direct_code_edits_at must be a list")
            if not isinstance(topo.get("allowed_coordinator_edit_globs"), list):
                topo_errors.append("allowed_coordinator_edit_globs must be a list")
            for k in ("max_parallel_l1", "max_parallel_l2_per_l1", "max_workers_per_l2"):
                v = topo.get(k)
                if not (isinstance(v, int) and not isinstance(v, bool) and v >= 1):
                    topo_errors.append(f"{k} must be a positive integer")
        if topo_errors:
            add_check("topology_config", "FAIL", "; ".join(topo_errors))
        else:
            add_check("topology_config", "PASS", "effective topology config valid")
    except Exception as exc:
        add_check("topology_config", "FAIL", f"error loading topology config: {exc}")

    # 5c. Topology guard hook
    guard_hook = plugin_root / "hooks" / "fractal_topology_guard.py"
    if guard_hook.is_file() and "fractal_topology_guard.py" in hooks_raw_text:
        add_check("topology_guard_hook", "PASS", f"present and wired ({guard_hook})")
    elif not guard_hook.is_file():
        add_check("topology_guard_hook", "WARN", f"missing ({guard_hook})")
    else:
        add_check("topology_guard_hook", "WARN", "present but not wired in hooks.json")

    # 6. Core runtime scripts
    scripts_dir = plugin_root / "scripts"
    expected_scripts = ("config_loader.py", "org_bus.py", "pcp_engine.py", "gh_board.py")
    missing_scripts = [s for s in expected_scripts if not (scripts_dir / s).is_file()]
    if missing_scripts:
        add_check("core_scripts", "WARN", f"missing: {', '.join(missing_scripts)}")
    else:
        add_check("core_scripts", "PASS", "all core scripts present")

    # 6b. GitHub Issues board pillar (config + gh_board.py)
    gh_script = scripts_dir / "gh_board.py"
    try:
        eff_gh_cfg = _load_effective_config(repo_dir=repo_dir)
        gh_obj = eff_gh_cfg.get("github")
        gh_errors: list[str] = []
        if not isinstance(gh_obj, dict):
            gh_errors.append("missing or non-object 'github'")
        else:
            if not isinstance(gh_obj.get("repo", ""), str):
                gh_errors.append("github.repo must be a string")
            if not isinstance(gh_obj.get("enforce_issue_binding", True), bool):
                gh_errors.append("github.enforce_issue_binding must be a boolean")
            if not isinstance(gh_obj.get("require_sub_issues_per_wave", True), bool):
                gh_errors.append("github.require_sub_issues_per_wave must be a boolean")
            if not isinstance(gh_obj.get("labels", {}), dict):
                gh_errors.append("github.labels must be an object")
            if not isinstance(gh_obj.get("peer_swarms", []), list):
                gh_errors.append("github.peer_swarms must be a list")
        if gh_errors:
            add_check("github_board", "FAIL", "; ".join(gh_errors))
        elif not gh_script.is_file():
            add_check("github_board", "WARN", f"missing ({gh_script})")
        else:
            gh_repo = str((gh_obj or {}).get("repo") or "").strip()
            enforce_txt = "enforced" if (gh_obj or {}).get("enforce_issue_binding", True) else "optional"
            repo_txt = f"repo={gh_repo}" if gh_repo else "repo=unconfigured"
            status_val = "PASS" if (ok_gh or not gh_repo) else "WARN"
            note = "" if (ok_gh or not gh_repo) else " (gh CLI unavailable)"
            add_check("github_board", status_val, f"gh_board.py ready ({repo_txt}, binding={enforce_txt}){note}")
    except Exception as exc:
        add_check("github_board", "FAIL", f"error loading github config: {exc}")

    # 7. Repo .ops state
    for rel in (".ops/MISSION.json", ".ops/CURRENT.md"):
        p = repo_dir / rel
        if p.is_file():
            add_check(rel, "PASS", f"present ({p})")
        else:
            add_check(rel, "WARN", f"missing ({p})")

    has_fail = any(c["status"] == "FAIL" for c in checks)
    if args.json:
        print(json.dumps({"ok": not has_fail, "checks": checks}, indent=2))
    else:
        for c in checks:
            print(f"[{c['status']:4s}] {c['name']:18s} - {c['detail']}")
        print("Result:", "FAIL" if has_fail else "OK")
    return 1 if has_fail else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus",
        description="Universal multi-level agent org OS & single-file model-tier CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="Adapt a repository with .ops/, AGENTS.md, and optional .codex/ hooks.")
    p_init.add_argument("repo_dir", help="Target repository directory.")
    p_init.add_argument("--project", help="Human-readable project name (defaults to directory name).")
    p_init.add_argument("--mission", help="Initial mission summary.")
    p_init.add_argument("--preset", help="Optional preset name from examples/ to apply to .ops/fractalpus.json.")
    p_init.add_argument("--codex-hooks", action="store_true", help="Also stamp .codex/hooks.json and .codex/run_hook.py.")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing stamped files.")
    p_init.set_defaults(func=cmd_init)

    # install
    p_install = sub.add_parser("install", help="Link or copy Fractalpus into the Antigravity plugins directory.")
    p_install.add_argument("--target", help="Override target plugin directory.")
    p_install.add_argument("--mode", choices=("symlink", "copy"), default="symlink", help="Install mode.")
    p_install.add_argument("--force", action="store_true", help="Replace existing target directory/link.")
    p_install.set_defaults(func=cmd_install)

    # models
    p_models = sub.add_parser("models", help="Inspect or update model tiers in one command.")
    models_sub = p_models.add_subparsers(dest="models_command", required=True)

    p_m_show = models_sub.add_parser("show", help="Show effective model tiers and bans.")
    p_m_show.add_argument("--repo", help="Repository directory to read .ops/fractalpus.json from.")
    p_m_show.add_argument("--config", help="Explicit config JSON path.")
    p_m_show.add_argument("--json", action="store_true", help="Output JSON.")
    p_m_show.set_defaults(func=cmd_models_show)

    p_m_set = models_sub.add_parser("set", help="Atomically update model tiers and/or banned models.")
    p_m_set.add_argument("--l0", help="Model ID for L0.")
    p_m_set.add_argument("--l1", help="Model ID for L1.")
    p_m_set.add_argument("--l2", help="Model ID for L2.")
    p_m_set.add_argument("--worker", help="Model ID for workers.")
    p_m_set.add_argument("--subagent", help="Model ID for subagents.")
    p_m_set.add_argument("--peer-sniper", dest="peer_sniper", help="Model ID for peer sniper / second-opinion reviewer.")
    p_m_set.add_argument("--ban", action="append", help="Banned model name/substring (repeatable or comma-separated).")
    p_m_set.add_argument("--clear-bans", action="store_true", help="Clear banned_models list.")
    p_m_set.add_argument("--repo", help="Repository directory whose .ops/fractalpus.json should be updated.")
    p_m_set.add_argument("--config", help="Explicit config JSON path to update.")
    p_m_set.set_defaults(func=cmd_models_set)

    # preset
    p_preset = sub.add_parser("preset", help="List or apply a config preset from examples/.")
    p_preset.add_argument("name", nargs="?", help="Preset name (e.g. balanced, frontier-heavy, budget-fast).")
    p_preset.add_argument("--list", action="store_true", help="List available presets.")
    p_preset.add_argument("--repo", help="Target repository directory.")
    p_preset.add_argument("--config", help="Explicit target config JSON path.")
    p_preset.set_defaults(func=cmd_preset)

    # doctor
    p_doctor = sub.add_parser("doctor", help="Validate config, git, gh CLI, hooks, and repo state.")
    p_doctor.add_argument("--repo", help="Repository directory to check.")
    p_doctor.add_argument("--json", action="store_true", help="Output JSON.")
    p_doctor.set_defaults(func=cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
