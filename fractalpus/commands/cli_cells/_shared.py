"""Shared helpers for cellular CLI implementation modules in cli_cells."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sys
import tempfile
import types
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._config_defaults import (
    _FALLBACK_DEFAULT_CONFIG,
    _MODEL_KEY_MAP,
    _VALID_L2_ENFORCE_MODES,
)

_CLI_MODULE: types.ModuleType | None = None


def set_cli_module(mod: types.ModuleType | None) -> None:
    """Register the active ``fractalpus_cli`` facade module for monkeypatch lookup."""
    global _CLI_MODULE
    _CLI_MODULE = mod


def get_cli_module() -> types.ModuleType | None:
    """Return the registered or loaded ``fractalpus_cli`` module, if any."""
    if _CLI_MODULE is not None:
        return _CLI_MODULE
    for key in ("scripts.fractalpus_cli", "fractalpus_cli"):
        mod = sys.modules.get(key)
        if mod is not None:
            return mod
    return None


def _cli_attr(name: str, default: Any) -> Any:
    """Return ``name`` from the active ``fractalpus_cli`` facade if explicitly set in its dict."""
    mod = get_cli_module()
    if mod is not None:
        mod_dict = getattr(mod, "__dict__", None)
        if isinstance(mod_dict, dict) and name in mod_dict:
            return mod_dict[name]
    return default


def _repo_root() -> Path:
    mod = get_cli_module()
    mod_file = getattr(mod, "__file__", None) if mod is not None else None
    if mod_file:
        cand = Path(mod_file).resolve().parent.parent
        if (cand / "scripts").is_dir():
            return cand
    return Path(__file__).resolve().parents[3]


def _sibling_scripts_dir() -> Path:
    return _repo_root() / "scripts"


def _is_windows() -> bool:
    return os.name == "nt" or sys.platform.startswith("win")


def _normalize_exit_code(code: Any) -> int:
    if code is None:
        return 0
    if isinstance(code, bool):
        return 0 if code else 1
    if isinstance(code, int):
        return code
    return 1


def _emit_output(payload: Any, out_path: str | Path | None = None) -> None:
    text = json.dumps(payload, indent=2) if isinstance(payload, (dict, list)) else str(payload)
    if out_path:
        dest = Path(out_path)
        _atomic_write_text(dest, text + ("\n" if not text.endswith("\n") else ""))
    else:
        print(text)


def find_plugin_root() -> Path:
    """Locate the Fractalpus plugin/repo root directory."""
    for env_var in ("FRACTALPUS_ROOT", "PLUGIN_ROOT"):
        env_root = os.environ.get(env_var, "").strip()
        if env_root:
            cand = Path(env_root).expanduser().resolve()
            if cand.is_dir():
                return cand
    source_root = _repo_root()
    if (source_root / "fractalpus.config.json").is_file():
        return source_root
    try:
        spec = importlib.util.find_spec("fractalpus")
    except (ImportError, ValueError):
        spec = None
    if spec is not None and spec.origin:
        bundled = Path(spec.origin).resolve().parent / "_plugin_root"
        if (bundled / "fractalpus.config.json").is_file():
            return bundled
    wheel_share = Path(sys.prefix) / "share" / "fractalpus"
    if (wheel_share / "fractalpus.config.json").is_file():
        return wheel_share
    return source_root


def _read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8-sig") as fh:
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


def _is_path_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        return False


def _load_script_from_file(mod_key: str, script_path: Path) -> Any | None:
    resolved_target = script_path.resolve()
    base_name = script_path.stem
    for candidate_mod in (
        sys.modules.get(mod_key),
        sys.modules.get(f"scripts.{base_name}"),
        sys.modules.get(base_name),
    ):
        candidate_file = getattr(candidate_mod, "__file__", None) if candidate_mod is not None else None
        if candidate_file:
            try:
                if Path(candidate_file).resolve() == resolved_target:
                    return candidate_mod
            except OSError:
                pass
    spec = importlib.util.spec_from_file_location(mod_key, resolved_target)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_key] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(mod_key, None)
        return None
    return mod


def _import_fractalpus_module(module_name: str, *, root: Path | None = None) -> Any:
    full_name = f"fractalpus.{module_name}"
    try:
        return importlib.import_module(full_name)
    except ImportError:
        pass
    base_root = root if root is not None else _repo_root()
    parts = [p for p in module_name.split(".") if p]
    rel = Path(*parts)
    target = base_root / "fractalpus" / rel.with_suffix(".py")
    if not target.is_file():
        pkg_init = base_root / "fractalpus" / rel / "__init__.py"
        if pkg_init.is_file():
            target = pkg_init
    if not target.is_file():
        raise ImportError(f"Could not find {full_name} at {target}")
    mod = _load_script_from_file(full_name, target)
    if mod is None:
        raise ImportError(f"Could not load {full_name} from {target}")
    return mod


def _load_script_module(module_name: str, *, plugin_root: Path | None = None) -> Any | None:
    for env_var in ("FRACTALPUS_ROOT", "PLUGIN_ROOT"):
        env_root = os.environ.get(env_var, "").strip()
        if not env_root:
            continue
        override_path = Path(env_root).expanduser().resolve() / "scripts" / f"{module_name}.py"
        if override_path.is_file():
            loaded = _load_script_from_file(f"_fractalpus_override_{module_name}", override_path)
            if loaded is not None:
                return loaded

    resolved_root = plugin_root if plugin_root is not None else _cli_attr("find_plugin_root", find_plugin_root)()
    root_scripts_dir = resolved_root / "scripts" if resolved_root is not None else None
    sibling_scripts_dir = _sibling_scripts_dir()
    explicit_root_has_script = (
        plugin_root is not None
        and root_scripts_dir is not None
        and (root_scripts_dir / f"{module_name}.py").is_file()
    )

    try:
        pkg_mod = importlib.import_module(f"scripts.{module_name}")
    except ImportError:
        pkg_mod = None
    if pkg_mod is not None:
        pkg_file_raw = getattr(pkg_mod, "__file__", None)
        if pkg_file_raw:
            pkg_file = Path(pkg_file_raw)
            in_root_scripts = root_scripts_dir is not None and _is_path_within(pkg_file, root_scripts_dir)
            in_sibling_scripts = _is_path_within(pkg_file, sibling_scripts_dir)
            if in_root_scripts or (not explicit_root_has_script and in_sibling_scripts):
                return pkg_mod

    candidate_dirs: list[Path] = []
    if root_scripts_dir is not None:
        candidate_dirs.append(root_scripts_dir)
    candidate_dirs.append(sibling_scripts_dir)

    seen_dirs: set[Path] = set()
    for scripts_dir in candidate_dirs:
        if not scripts_dir.is_dir():
            continue
        try:
            resolved_dir = scripts_dir.resolve()
        except OSError:
            resolved_dir = scripts_dir
        if resolved_dir in seen_dirs:
            continue
        seen_dirs.add(resolved_dir)
        script_path = resolved_dir / f"{module_name}.py"
        if not script_path.is_file():
            continue
        loaded = _load_script_from_file(f"_fractalpus_script_{module_name}", script_path)
        if loaded is not None:
            return loaded
    return None


# Re-export config/model/preset/version helpers so existing callers keep importing from _shared.
from fractalpus.commands.cli_cells._config_helpers import (  # noqa: E402
    _apply_preset_to_path,
    _detect_github_repo,
    _detect_repo_slug,
    _find_banned_substring,
    _get_banned_list,
    _get_env_banned_substrings,
    _get_models_dict,
    _get_resolved_role_overrides,
    _list_presets,
    _load_base_config,
    _load_effective_config,
    _merge_banned_models,
    _read_plugin_meta,
    _read_version_from_plugin_json,
    _read_version_from_pyproject,
    _render_template,
    _resolve_preset_path,
    _resolve_target_config_path,
    _resolve_writable_or_error,
    _resolve_writable_target_config_path,
    _try_load_config_module,
    _try_load_migrations_module,
    _try_load_profiler_module,
    _try_load_rsi_metrics_module,
    _with_l3_model_defaults,
    get_plugin_version,
)

BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "_FALLBACK_DEFAULT_CONFIG", "_MODEL_KEY_MAP", "_VALID_L2_ENFORCE_MODES",
    "set_cli_module", "get_cli_module", "_cli_attr", "_is_windows",
    "_normalize_exit_code", "_emit_output", "find_plugin_root", "_read_json",
    "_atomic_write_text", "_atomic_write_json", "_deep_merge", "_is_path_within",
    "_load_script_from_file", "_import_fractalpus_module", "_load_script_module",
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
