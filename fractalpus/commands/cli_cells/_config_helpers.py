"""Config, model-tier, preset, repo-detection, and version helpers for cli_cells."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._config_defaults import _FALLBACK_DEFAULT_CONFIG
from fractalpus.commands.cli_cells._shared import (
    _atomic_write_json,
    _cli_attr,
    _deep_merge,
    _load_script_module,
    _read_json,
    find_plugin_root,
)
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs


def _try_load_config_module(
    repo_dir: Path | None = None, config_path: Path | None = None
) -> dict[str, Any] | None:
    plugin_root = _cli_attr("find_plugin_root", find_plugin_root)()
    config_loader = _cli_attr("_load_script_module", _load_script_module)("config_loader", plugin_root=plugin_root)
    if config_loader is None:
        return None
    fn = getattr(config_loader, "load_config", None)
    if not callable(fn):
        return None
    try:
        return fn(cwd=repo_dir, plugin_root=plugin_root, explicit_config_path=config_path)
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
    return _cli_attr("find_plugin_root", find_plugin_root)() / "fractalpus.config.json"


def _resolve_writable_target_config_path(
    *, config_arg: str | None, repo_arg: str | None, user_config: bool = False
) -> Path:
    plugin_root = _cli_attr("find_plugin_root", find_plugin_root)()
    config_loader_mod = _cli_attr("_load_script_module", _load_script_module)("config_loader", plugin_root=plugin_root)
    resolve_fn = getattr(config_loader_mod, "resolve_writable_config_path", None) if config_loader_mod is not None else None
    if not callable(resolve_fn):
        if config_loader_mod is not None and not isinstance(config_loader_mod, types.ModuleType) and config_arg:
            target = Path(config_arg).expanduser().resolve()
            try:
                target.relative_to(plugin_root.resolve())
            except ValueError:
                return target
            raise RuntimeError(f"Refusing to write inside plugin root: {target}")
        raise RuntimeError("config_loader.resolve_writable_config_path is unavailable")
    return resolve_fn(
        config_path=config_arg,
        repo_root=repo_arg,
        user_config=user_config,
        cwd=Path.cwd().resolve(),
        plugin_root=plugin_root,
    )


def _resolve_writable_or_error(
    *, config_arg: str | None, repo_arg: str | None, emit_json: bool = False
) -> Path | None:
    plugin_root = _cli_attr("find_plugin_root", find_plugin_root)()
    config_loader_mod = _cli_attr("_load_script_module", _load_script_module)("config_loader", plugin_root=plugin_root)
    config_error_cls = getattr(config_loader_mod, "ConfigError", None) if config_loader_mod is not None else None
    try:
        return _resolve_writable_target_config_path(config_arg=config_arg, repo_arg=repo_arg)
    except Exception as exc:
        if (
            isinstance(config_error_cls, type)
            and issubclass(config_error_cls, BaseException)
            and isinstance(exc, config_error_cls)
        ) or type(exc).__name__ == "ConfigError":
            msg = json.dumps({"error": str(exc)}) if emit_json else f"error: {exc}"
            print(msg, file=sys.stderr)
            return None
        raise


def _try_load_migrations_module() -> Any | None:
    return _cli_attr("_load_script_module", _load_script_module)("migrations")


def _try_load_profiler_module() -> Any | None:
    return _cli_attr("_load_script_module", _load_script_module)("repo_profiler")


def _try_load_rsi_metrics_module() -> Any | None:
    return _cli_attr("_load_script_module", _load_script_module)("rsi_metrics")


def _load_effective_config(repo_dir: Path | None = None, config_path: Path | None = None) -> dict[str, Any]:
    plugin_root = _cli_attr("find_plugin_root", find_plugin_root)()
    loaded = _try_load_config_module(repo_dir=repo_dir, config_path=config_path)
    if isinstance(loaded, dict):
        return loaded
    cfg = _load_base_config(plugin_root)
    user_cfg = Path.home() / ".config" / "fractalpus" / "config.json"
    if user_cfg.is_file():
        cfg = _deep_merge(cfg, _read_json(user_cfg))
    if repo_dir is not None:
        for name in (".ops/ORG_CONFIG.json", ".ops/fractalpus.json", ".ops/fractalpus.local.json"):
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


def _get_env_banned_substrings() -> list[str]:
    raw = os.environ.get("FRACTALPUS_BANNED_MODELS", "").strip()
    return [item.strip() for item in raw.split(",") if item.strip()] if raw else []


def _merge_banned_models(*sources: Any) -> dict[str, list[str]]:
    univ: list[str] = []
    child_only: list[str] = []
    seen_univ: set[str] = set()
    seen_child: set[str] = set()

    def _add(target: list[str], seen: set[str], value: Any) -> None:
        cleaned = str(value).strip()
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            target.append(cleaned)

    for bm in sources:
        if isinstance(bm, dict):
            for item in (bm.get("universal_substrings") or []):
                _add(univ, seen_univ, item)
            for item in (bm.get("child_only_substrings") or []):
                _add(child_only, seen_child, item)
        elif isinstance(bm, list):
            for item in bm:
                _add(univ, seen_univ, item)
    return {"universal_substrings": univ, "child_only_substrings": child_only}


def _find_banned_substring(model: str, cfg: dict[str, Any], *, allow_l0: bool = False) -> str | None:
    low = str(model or "").strip().lower()
    if not low:
        return None
    bm = cfg.get("banned_models")
    univ: list[str] = []
    child_only: list[str] = []
    if isinstance(bm, dict):
        univ = [str(s).strip().lower() for s in (bm.get("universal_substrings") or []) if str(s).strip()]
        if not allow_l0:
            child_only = [str(s).strip().lower() for s in (bm.get("child_only_substrings") or []) if str(s).strip()]
    elif isinstance(bm, list):
        univ = [str(s).strip().lower() for s in bm if str(s).strip()]
    return next((sub for sub in (*univ, *child_only) if sub in low), None)


def _with_l3_model_defaults(models: dict[str, str]) -> dict[str, str]:
    out = dict(models)
    if not out.get("l3", "").strip():
        fb = (out.get("worker") or out.get("l2") or "").strip()
        if fb:
            out["l3"] = fb
    if not out.get("l3_subagent", "").strip():
        fb = (out.get("subagent") or out.get("worker") or out.get("l3") or "").strip()
        if fb:
            out["l3_subagent"] = fb
    return out


def _get_resolved_role_overrides(cfg: dict[str, Any]) -> dict[str, str]:
    raw_models = cfg.get("models")
    if not isinstance(raw_models, dict) or not isinstance(raw_models.get("role_overrides"), dict):
        return {}
    aliases = raw_models.get("aliases") if isinstance(raw_models.get("aliases"), dict) else {}
    effective_models = _with_l3_model_defaults(_get_models_dict(cfg))
    tier_keys = ("l0", "l1", "l2", "l3", "l3_subagent", "worker", "subagent", "peer_sniper")
    resolved: dict[str, str] = {}
    for role, target in raw_models["role_overrides"].items():
        if not isinstance(role, str) or not isinstance(target, str):
            continue
        r, t = role.strip(), target.strip()
        if not r or not t:
            continue
        val = effective_models.get(t.lower(), "").strip() if t.lower() in tier_keys else t
        val = val or t
        alias_val = aliases.get(val)
        resolved[r] = alias_val.strip() if isinstance(alias_val, str) and alias_val.strip() else val
    return resolved


def _render_template(template_text: str, values: dict[str, str]) -> str:
    out = template_text
    for key, val in values.items():
        out = out.replace(f"{{{{{key}}}}}", val)
    return out


def _detect_github_repo(repo_dir: Path) -> str:
    profiler_mod = _try_load_profiler_module()
    detector = getattr(profiler_mod, "detect_github_repo", None) if profiler_mod is not None else None
    if callable(detector):
        detected = detector(repo_dir)
        return str(detected) if detected else ""
    from urllib.parse import urlsplit

    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=5, check=False,
            **headless_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    raw = proc.stdout.strip()
    if not raw or any(ch.isspace() for ch in raw):
        return ""
    scp = re.match(r"^[^/@\s:]+@(?P<host>github\.com):(?P<path>[^?\s#]+)$", raw, re.IGNORECASE)
    if scp:
        rel_path = scp.group("path")
    else:
        parsed = urlsplit(raw)
        if parsed.scheme.lower() not in {"https", "http", "ssh", "git"}:
            return ""
        try:
            _ = parsed.port
        except ValueError:
            return ""
        if (parsed.hostname or "").lower() != "github.com":
            return ""
        rel_path = parsed.path
    cleaned = rel_path.strip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    parts = [p for p in cleaned.split("/") if p]
    if len(parts) < 2 or parts[0] in {".", ".."} or parts[1] in {".", ".."} or ":" in parts[0] or ":" in parts[1]:
        return ""
    return f"{parts[0]}/{parts[1]}"


def _detect_repo_slug(repo_dir: Path) -> str:
    detected = _detect_github_repo(repo_dir)
    if detected:
        return detected
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=5, check=False,
            **headless_subprocess_kwargs(),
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
    return ""


def _list_presets(plugin_root: Path) -> list[Path]:
    examples_dir = plugin_root / "examples"
    return sorted(p for p in examples_dir.glob("*.json") if p.is_file()) if examples_dir.is_dir() else []


def _resolve_preset_path(plugin_root: Path, name: str) -> Path:
    examples_dir = plugin_root / "examples"
    direct = Path(name).expanduser()
    if direct.is_file():
        return direct.resolve()
    for cand in (examples_dir / name, examples_dir / f"{name}.json", examples_dir / f"preset-{name}.json"):
        if cand.is_file():
            return cand.resolve()
    available = [p.stem for p in _list_presets(plugin_root)]
    raise FileNotFoundError(f"Preset {name!r} not found in {examples_dir}. Available: {', '.join(available) or '(none)'}")


def _apply_preset_to_path(preset_path: Path, target_path: Path) -> dict[str, Any]:
    plugin_root = _cli_attr("find_plugin_root", find_plugin_root)()
    base = _read_json(target_path) if target_path.is_file() else _load_base_config(plugin_root)
    merged = _deep_merge(base, _read_json(preset_path))
    _atomic_write_json(target_path, merged)
    return merged


def _read_plugin_meta(path: Path) -> dict[str, Any] | None:
    meta_path = path / "plugin.json"
    if not meta_path.is_file():
        return None
    try:
        return _read_json(meta_path)
    except Exception:
        return None


def _read_version_from_plugin_json(plugin_root: Path) -> str | None:
    meta = _read_plugin_meta(plugin_root)
    ver = meta.get("version") if meta else None
    return ver.strip() if isinstance(ver, str) and ver.strip() else None


def _read_version_from_pyproject(plugin_root: Path) -> str | None:
    pyproject = plugin_root / "pyproject.toml"
    if not pyproject.is_file():
        return None
    try:
        raw = pyproject.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        import tomllib  # type: ignore[import-not-found]
        ver = (tomllib.loads(raw).get("project") or {}).get("version")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    except Exception:
        pass
    in_project = False
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            in_project = s == "[project]"
        elif in_project:
            m = re.match(r'^version\s*=\s*["\']([^"\']+)["\']\s*$', s)
            if m:
                return m.group(1).strip()
    return None


def get_plugin_version(plugin_root: Path | None = None) -> str:
    root = plugin_root.resolve() if plugin_root is not None else _cli_attr("find_plugin_root", find_plugin_root)()
    return _read_version_from_plugin_json(root) or _read_version_from_pyproject(root) or "0.0.0"


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "_try_load_config_module", "_load_base_config", "_resolve_target_config_path",
    "_resolve_writable_target_config_path", "_resolve_writable_or_error",
    "_try_load_migrations_module", "_try_load_profiler_module",
    "_try_load_rsi_metrics_module", "_load_effective_config", "_get_models_dict",
    "_get_banned_list", "_get_env_banned_substrings", "_merge_banned_models",
    "_find_banned_substring", "_with_l3_model_defaults",
    "_get_resolved_role_overrides", "_render_template", "_detect_github_repo",
    "_detect_repo_slug", "_list_presets", "_resolve_preset_path",
    "_apply_preset_to_path", "_read_plugin_meta", "_read_version_from_plugin_json",
    "_read_version_from_pyproject", "get_plugin_version",
)
