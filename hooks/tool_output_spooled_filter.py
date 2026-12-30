"""PostToolUse oversized output keep-filter and lossless SHA-256 disk spool.

When tool output reaches ``DEFAULT_THRESHOLD_BYTES`` (4KB), writes the full
raw text to ``.ops/tool_spools/<sha256>.txt``, extracts deterministic receipts
(exit code, file paths, SHAs, PR URLs, failing assertions), runs a two-stage
Jev System-1 -> Fast LLM (gemini-helium-low) keep-filter reusing
``scripts/jev_tile_search.py``, returns a compact ~600B receipt card, and logs
free spool-reread Brier calibration labels to ``.ops/routing_ledger.jsonl``.
Pure Python 3.10+ standard library.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
from typing import Any, Callable

_REPO_ROOT = Path(__file__).resolve().parent.parent

try:
    from hooks import _hook_envelope as _env
except ImportError:
    try:
        import _hook_envelope as _env  # type: ignore[no-redef]
    except ImportError:
        import importlib.util as _importlib_util

        _env_path = Path(__file__).resolve().parent / "_hook_envelope.py"
        _env_spec = _importlib_util.spec_from_file_location("hooks._hook_envelope", _env_path)
        if _env_spec is None or _env_spec.loader is None:
            raise ImportError(f"Could not locate {_env_path}")
        _env = _importlib_util.module_from_spec(_env_spec)  # type: ignore[assignment]
        sys.modules.setdefault("hooks._hook_envelope", _env)
        _env_spec.loader.exec_module(_env)


_SCRIPT_LOAD_ERRORS: dict[str, str] = {}


def _load_script_module(module_name: str, *, required: bool = False):
    errors: list[str] = []
    try:
        mod = __import__(f"scripts.{module_name}", fromlist=[module_name])
        _SCRIPT_LOAD_ERRORS.pop(module_name, None)
        return mod
    except (ImportError, OSError) as exc:
        errors.append(f"pkg:{type(exc).__name__}:{exc}")
    cached = sys.modules.get(module_name)
    if cached is not None:
        _SCRIPT_LOAD_ERRORS.pop(module_name, None)
        return cached
    try:
        mod = _env.load_script_module(module_name)
        sys.modules.setdefault(module_name, mod)
        _SCRIPT_LOAD_ERRORS.pop(module_name, None)
        return mod
    except (ImportError, OSError) as exc:
        errors.append(f"env:{type(exc).__name__}:{exc}")
    script_path = _REPO_ROOT / "scripts" / f"{module_name}.py"
    if script_path.is_file():
        import importlib.util as _importlib_util

        spec_name = f"scripts.{module_name}"
        prev_pkg_mod = sys.modules.get(spec_name)
        prev_bare_mod = sys.modules.get(module_name)
        try:
            spec = _importlib_util.spec_from_file_location(spec_name, script_path)
            if spec is None or spec.loader is None:
                raise ImportError(f"Unable to load {module_name} from {script_path}")
            mod = _importlib_util.module_from_spec(spec)
            sys.modules[spec_name] = mod
            sys.modules.setdefault(module_name, mod)
            spec.loader.exec_module(mod)
            _SCRIPT_LOAD_ERRORS.pop(module_name, None)
            return mod
        except (ImportError, OSError) as exc:
            if prev_pkg_mod is None:
                sys.modules.pop(spec_name, None)
            else:
                sys.modules[spec_name] = prev_pkg_mod
            if prev_bare_mod is None:
                sys.modules.pop(module_name, None)
            else:
                sys.modules[module_name] = prev_bare_mod
            errors.append(f"file:{type(exc).__name__}:{exc}")
            _SCRIPT_LOAD_ERRORS[module_name] = errors[-1][:240]
            if required:
                raise
            return None
    _SCRIPT_LOAD_ERRORS[module_name] = (errors[-1] if errors else f"missing:{script_path}")[:240]
    if required:
        raise ImportError(
            f"Could not load script module {module_name!r}: {_SCRIPT_LOAD_ERRORS[module_name]}"
        )
    return None


jev_tile_search = _load_script_module("jev_tile_search", required=False)
jev_adapter = _load_script_module("jev_adapter")
config_loader = _load_script_module("config_loader")
org_vitals = _load_script_module("org_vitals")


def _load_hook_accelerators() -> Any | None:
    """Lazy-load ``fractalpus.intel.hook_accelerators`` (pure-stdlib, fail-open)."""
    mod_name = "fractalpus.intel.hook_accelerators"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    acc_path = _REPO_ROOT / "fractalpus" / "intel" / "hook_accelerators.py"
    if acc_path.is_file():
        import importlib.util as _importlib_util

        try:
            spec = _importlib_util.spec_from_file_location(mod_name, acc_path)
            if spec is not None and spec.loader is not None:
                mod = _importlib_util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                spec.loader.exec_module(mod)
                return mod
        except Exception:
            sys.modules.pop(mod_name, None)
    try:
        return __import__(mod_name, fromlist=["summarize_spooled_output"])
    except Exception:
        return None

DEFAULT_THRESHOLD_BYTES = 4096
DEFAULT_SPOOL_DIR = Path(".ops") / "tool_spools"
DEFAULT_LEDGER_PATH = Path(".ops") / "routing_ledger.jsonl"
DEFAULT_JEV_BUDGET_TILES = 16
MAX_JEV_BUDGET_TILES = 256
DEFAULT_JEV_BUDGET_INPUT_BYTES = 131072
MAX_JEV_BUDGET_INPUT_BYTES = 16 * 1024 * 1024
MAX_JEV_BUDGET_TIMEOUT_S = 2.5
MAX_JEV_THREAD_JOIN_S = 2.8
DEFAULT_KEEP_CRITERIA = (
    "failure_root_cause",
    "binding_decision_or_sha",
    "is_dead_end_noise",
    "security_or_secret_risk",
)
TARGET_CARD_MAX_BYTES = 650

_EXIT_CODE_RE = re.compile(
    r"(?:exit\s+code[:\s]+|exited\s+with\s+code\s+|returncode=)(\d+)",
    re.IGNORECASE,
)
_FILE_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\[^\s\"'<>|]+|(?<![A-Za-z0-9_.-/])[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9]{1,8})"
)
_SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b")
_PR_URL_RE = re.compile(r"https://github\.com/[^\s/]+/[^\s/]+/pull/\d+")
_FAILING_LINE_RE = re.compile(
    r"(?:AssertionError|FAILED\s+|ERROR:|Traceback \(most recent call last\)|^E\s{2,})",
)
_SECRET_HINT_RE = re.compile(
    r"(?:BEGIN [A-Z ]*PRIVATE KEY|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})"
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _append_capability_ledger_event(
    ops_dir: Path,
    capability_id: str,
    *,
    kind: str,
    outcome: str = "ok",
    detail: Mapping[str, Any] | None = None,
) -> None:
    """Append a genuine stdlib-safe JSONL record to `<ops_dir>/capability_ledger.jsonl` (fail-open)."""
    try:
        ledger_path = ops_dir / "capability_ledger.jsonl"
        record: dict[str, Any] = {
            "ts": _utc_now(),
            "capability_id": capability_id,
            "kind": kind,
            "status": outcome,
            "outcome": outcome,
            "provenance": "live_execution",
        }
        if detail:
            record["detail"] = dict(detail)
        line_bytes = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(str(ledger_path), flags, 0o644)
        except FileNotFoundError:
            ops_dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(ledger_path), flags, 0o644)
        try:
            os.write(fd, line_bytes)
        finally:
            os.close(fd)
    except Exception:
        pass


def _unique_capped(items: Sequence[str], cap: int = 8) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        cleaned = item.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
        if len(out) >= cap:
            break
    return out


def _is_plugin_install_dir(path: Path) -> bool:
    """Return True when ``path`` is a Fractalpus plugin install dir rather than a user repo."""
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    norm = resolved.as_posix().lower().rstrip("/")
    if "/.gemini/config/plugins/fractalpus/" in norm + "/" or "/_plugin_root/" in norm + "/":
        return True
    is_git_checkout = (resolved / ".git").exists()
    if not is_git_checkout:
        if (resolved / "_plugin_root").is_dir() or (resolved / "fractalpus" / "_plugin_root").is_dir():
            return True
        env_plugin = os.environ.get("PLUGIN_ROOT", "").strip()
        if env_plugin:
            try:
                plugin_res = Path(env_plugin).resolve()
                if not (plugin_res / ".git").exists() and (
                    resolved == plugin_res or plugin_res in resolved.parents
                ):
                    return True
            except OSError:
                pass
    return False


def _resolve_workspace_root_from_payload(
    payload: Mapping[str, Any] | None = None,
    *,
    start: str | Path | None = None,
) -> Path | None:
    """Resolve a non-plugin workspace root from payload/env/start candidates."""
    candidates: list[Path] = []
    if start is not None and str(start).strip():
        candidates.append(Path(start))
    if isinstance(payload, Mapping):
        raw_cwd = payload.get("cwd")
        if isinstance(raw_cwd, str) and raw_cwd.strip():
            candidates.append(Path(raw_cwd.strip()))
        for key in ("workspacePaths", "workspace_paths", "workspace_roots"):
            raw_list = payload.get(key)
            if isinstance(raw_list, Sequence) and not isinstance(raw_list, (str, bytes)):
                for item in raw_list:
                    if isinstance(item, str) and item.strip():
                        candidates.append(Path(item.strip()))
    env_ws = os.environ.get("FRACTALPUS_WORKSPACE_ROOT", "").strip()
    if env_ws:
        candidates.append(Path(env_ws))
    try:
        candidates.append(Path.cwd())
    except OSError:
        pass

    for cand in candidates:
        if _is_plugin_install_dir(cand):
            continue
        root = _env.find_repo_root(cand)
        if root is not None and not _is_plugin_install_dir(root):
            return root
        if not _is_plugin_install_dir(cand):
            return cand
    return None


def _resolve_default_ops_dir(
    start: str | Path | None = None,
    *,
    payload: Mapping[str, Any] | None = None,
) -> Path | None:
    ws_root = _resolve_workspace_root_from_payload(payload, start=start)
    if ws_root is None or _is_plugin_install_dir(ws_root):
        return None
    ops_dir = _env.resolve_ops_dir(ws_root)
    if _is_plugin_install_dir(ops_dir) or _is_plugin_install_dir(ops_dir.parent):
        return None
    return ops_dir


def _resolve_default_spool_dir(
    start: str | Path | None = None,
    *,
    payload: Mapping[str, Any] | None = None,
) -> Path | None:
    ops_dir = _resolve_default_ops_dir(start, payload=payload)
    return (ops_dir / "tool_spools") if ops_dir is not None else None


def _resolve_default_ledger_path(
    start: str | Path | None = None,
    *,
    payload: Mapping[str, Any] | None = None,
) -> Path | None:
    ops_dir = _resolve_default_ops_dir(start, payload=payload)
    return (ops_dir / "routing_ledger.jsonl") if ops_dir is not None else None


def write_spool(
    raw_text: str,
    *,
    spool_dir: str | Path | None = None,
) -> tuple[Path, str]:
    """Write full raw output to a content-addressed ``<sha256>.txt`` spool file."""
    data = raw_text.encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    target_dir = Path(spool_dir) if spool_dir is not None else _resolve_default_spool_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    spool_path = target_dir / f"{digest}.txt"
    if not spool_path.exists():
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=target_dir,
                prefix=f".{digest}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_fh:
                tmp_path = Path(tmp_fh.name)
                tmp_fh.write(data)
            os.replace(tmp_path, spool_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
    return spool_path, digest


def extract_deterministic_receipts(raw_text: str) -> dict[str, Any]:
    """Extract deterministic receipts without any LLM call."""
    exit_code: int | None = None
    m_exit = _EXIT_CODE_RE.search(raw_text)
    if m_exit:
        try:
            exit_code = int(m_exit.group(1))
        except ValueError:
            exit_code = None

    file_paths = _unique_capped(_FILE_PATH_RE.findall(raw_text), cap=8)
    # Keep likely git SHAs (avoid pure decimal strings like line numbers or timestamps).
    raw_shas = [s for s in _SHA_RE.findall(raw_text) if not s.isdigit()]
    shas = _unique_capped(raw_shas, cap=6)
    pr_urls = _unique_capped(_PR_URL_RE.findall(raw_text), cap=4)

    failing_lines: list[str] = []
    for line in raw_text.splitlines():
        if _FAILING_LINE_RE.search(line):
            failing_lines.append(line.strip()[:160])
            if len(failing_lines) >= 5:
                break

    has_secret_risk = bool(_SECRET_HINT_RE.search(raw_text))
    return {
        "exit_code": exit_code,
        "file_paths": file_paths,
        "shas": shas,
        "pr_urls": pr_urls,
        "failing_assertions": failing_lines,
        "has_secret_risk": has_secret_risk,
    }


def _find_repo_root(start: str | Path | None = None) -> Path | None:
    """Walk upward from ``start`` (or cwd) to locate a non-plugin repo root with ``.ops`` or ``.git``."""
    base = Path(start) if start is not None else Path.cwd()
    if _is_plugin_install_dir(base):
        return None
    root = _env.find_repo_root(base)
    if root is None or _is_plugin_install_dir(root):
        return None
    if (root / ".ops").exists() or (root / ".git").exists():
        return root
    return None


def _load_raw_jev_overlay(
    *,
    repo_root: str | Path | None = None,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Read raw JSON overlays in canonical ``config_loader`` precedence order.

    Precedence (lowest -> highest; plugin defaults excluded so monkeypatched
    ``config_loader.resolve_jev_config`` values are not shadowed):
      1. User configs: ``$FRACTALPUS_USER_CONFIG`` alone when set, else
         ``~/.config/fractalpus/config.json`` -> ``~/.fractalpus/config.json``
      2. Repo configs under ``<repo_root>/.ops/``:
         ``ORG_CONFIG.json`` -> ``fractalpus.json`` -> ``fractalpus.local.json``
      3. ``$FRACTALPUS_CONFIG`` (when set)
      4. Explicit ``config_path`` argument (highest override)

    Only strict ``bool`` values are accepted for boolean flags (strings like
    ``"false"`` or ints are ignored).
    """
    candidates: list[Path] = []

    env_user = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
    if env_user:
        candidates.append(Path(env_user))
    else:
        home = Path.home()
        candidates.append(home / ".config" / "fractalpus" / "config.json")
        candidates.append(home / ".fractalpus" / "config.json")

    resolved_root = Path(repo_root) if repo_root is not None else _find_repo_root()
    if resolved_root is not None:
        ops_dir = resolved_root / ".ops"
        for fname in ("ORG_CONFIG.json", "fractalpus.json", "fractalpus.local.json"):
            candidates.append(ops_dir / fname)

    env_cfg = os.environ.get("FRACTALPUS_CONFIG", "").strip()
    if env_cfg:
        candidates.append(Path(env_cfg))
    if config_path is not None:
        candidates.append(Path(config_path))

    merged: dict[str, Any] = {}
    merged_hooks: dict[str, bool] = {}
    merged_budget: dict[str, Any] = {}
    has_effective_hook = False
    effective_hook_enabled = False
    for path in candidates:
        try:
            if not path.is_file():
                continue
            raw_data = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(raw_data, Mapping):
            continue
        jev_raw = raw_data.get("jev")
        if not isinstance(jev_raw, Mapping):
            continue
        if "enabled" in jev_raw and isinstance(jev_raw["enabled"], bool):
            merged["enabled"] = jev_raw["enabled"]
        raw_thresh = jev_raw.get("spool_threshold_bytes")
        if isinstance(raw_thresh, int) and not isinstance(raw_thresh, bool) and raw_thresh > 0:
            merged["spool_threshold_bytes"] = raw_thresh
        if "host_supports_output_replacement" in jev_raw and isinstance(
            jev_raw["host_supports_output_replacement"], bool
        ):
            merged["host_supports_output_replacement"] = jev_raw["host_supports_output_replacement"]
        if "host_replacement_acknowledged" in jev_raw and isinstance(
            jev_raw["host_replacement_acknowledged"], bool
        ):
            merged["host_replacement_acknowledged"] = jev_raw["host_replacement_acknowledged"]
        elif "host_acknowledged_replacement" in jev_raw and isinstance(
            jev_raw["host_acknowledged_replacement"], bool
        ):
            merged["host_replacement_acknowledged"] = jev_raw["host_acknowledged_replacement"]
        if "allow_unreplaced_spool_jev" in jev_raw and isinstance(
            jev_raw["allow_unreplaced_spool_jev"], bool
        ):
            merged["allow_unreplaced_spool_jev"] = jev_raw["allow_unreplaced_spool_jev"]
        raw_hooks = jev_raw.get("live_hooks")
        if isinstance(raw_hooks, Mapping):
            layer_canonical: bool | None = None
            layer_alias: bool | None = None
            if "tool_output_filter" in raw_hooks and isinstance(raw_hooks["tool_output_filter"], bool):
                layer_canonical = raw_hooks["tool_output_filter"]
                merged_hooks["tool_output_filter"] = layer_canonical
            if "post_tool_use_filter" in raw_hooks and isinstance(raw_hooks["post_tool_use_filter"], bool):
                layer_alias = raw_hooks["post_tool_use_filter"]
                merged_hooks["post_tool_use_filter"] = layer_alias
            if layer_canonical is not None:
                # Canonical key wins over alias within the same layer and overrides lower layers.
                effective_hook_enabled = layer_canonical
                has_effective_hook = True
            elif layer_alias is not None:
                effective_hook_enabled = layer_alias
                has_effective_hook = True
        raw_budget = jev_raw.get("budget")
        if isinstance(raw_budget, Mapping):
            for bk, bv in raw_budget.items():
                if isinstance(bk, str) and bk.strip() and bv is not None:
                    merged_budget[bk.strip()] = bv
    if merged_hooks:
        merged["live_hooks"] = merged_hooks
    if merged_budget:
        merged["budget"] = merged_budget
    if has_effective_hook:
        merged["effective_hook_enabled"] = effective_hook_enabled
    return merged


def _coerce_positive_int(raw: Any, default: int, ceiling: int) -> int:
    import math as _math

    if isinstance(raw, bool) or raw is None:
        return default
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, float):
        if not _math.isfinite(raw):
            return default
        val = int(raw)
    elif isinstance(raw, str):
        try:
            fval = float(raw.strip())
            if not _math.isfinite(fval):
                return default
            val = int(fval)
        except ValueError:
            return default
    else:
        return default
    if val < 1:
        return default
    return min(ceiling, val)


def _coerce_nonneg_int(raw: Any, default: int, ceiling: int) -> int:
    if isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        val = int(raw.strip())
    else:
        return default
    if val < 0:
        return 0
    return min(ceiling, val)


def _coerce_float_range(raw: Any, default: float, lo: float, hi: float) -> float:
    import math as _math

    if isinstance(raw, bool) or raw is None:
        return min(hi, max(lo, default))
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return min(hi, max(lo, default))
    if not _math.isfinite(val):
        return min(hi, max(lo, default))
    return min(hi, max(lo, val))


def _default_jev_model_slug() -> str:
    if config_loader is not None:
        slug = getattr(config_loader, "MODEL_SLUG_JEV_1_16_0", None)
        if isinstance(slug, str) and slug.strip():
            return slug.strip()
        defaults = getattr(config_loader, "_FALLBACK_DEFAULTS", None)
        if isinstance(defaults, Mapping):
            jev_def = defaults.get("jev")
            if isinstance(jev_def, Mapping) and isinstance(jev_def.get("model"), str) and jev_def["model"].strip():
                return jev_def["model"].strip()
    return "jev-1.16.0"


def _resolve_live_filter_settings(
    *,
    transport: Any | None = None,
    repo_root: str | Path | None = None,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Resolve effective config-controlled live Jev filter settings.

    Fail-closed: ``live`` is True only when config explicitly enables
    ``jev.live_hooks.tool_output_filter`` or ``jev.live_hooks.post_tool_use_filter``
    (strict JSON booleans only), Jev is configured (or a transport is injected),
    and the W105-J ``compute_judgment_cache_key`` gate passes.
    """
    jev_cfg: dict[str, Any] = {}
    if config_loader is not None:
        try:
            resolve_fn = getattr(config_loader, "resolve_jev_config", None)
            if callable(resolve_fn):
                try:
                    loaded = resolve_fn(cwd=repo_root) if repo_root is not None else resolve_fn()
                except TypeError:
                    loaded = resolve_fn()
                if isinstance(loaded, Mapping):
                    jev_cfg = dict(loaded)
            else:
                load_fn = getattr(config_loader, "load_config", None)
                if callable(load_fn):
                    try:
                        loaded = load_fn(repo_root) if repo_root is not None else load_fn()
                    except TypeError:
                        loaded = load_fn()
                    if isinstance(loaded, Mapping) and isinstance(loaded.get("jev"), Mapping):
                        jev_cfg = dict(loaded["jev"])
        except Exception:
            jev_cfg = {}

    raw_overlay: dict[str, Any] = {}
    if repo_root is not None or config_path is not None or config_loader is None or bool(jev_cfg):
        raw_overlay = _load_raw_jev_overlay(repo_root=repo_root, config_path=config_path)

    if raw_overlay.get("enabled") is False:
        enabled = False
    elif "enabled" in jev_cfg and isinstance(jev_cfg["enabled"], bool):
        enabled = jev_cfg["enabled"]
    elif "enabled" in raw_overlay and isinstance(raw_overlay["enabled"], bool):
        enabled = raw_overlay["enabled"]
    else:
        enabled = True

    jev_hooks = jev_cfg.get("live_hooks") if isinstance(jev_cfg.get("live_hooks"), Mapping) else {}
    cfg_canonical = jev_hooks.get("tool_output_filter") if isinstance(jev_hooks.get("tool_output_filter"), bool) else None
    cfg_alias = jev_hooks.get("post_tool_use_filter") if isinstance(jev_hooks.get("post_tool_use_filter"), bool) else None
    if cfg_canonical is not None:
        base_hook = cfg_canonical
    elif cfg_alias is not None:
        base_hook = cfg_alias
    else:
        base_hook = False

    if "effective_hook_enabled" in raw_overlay and isinstance(raw_overlay["effective_hook_enabled"], bool):
        hook_enabled = raw_overlay["effective_hook_enabled"]
    else:
        hook_enabled = base_hook

    raw_thresh = jev_cfg.get("spool_threshold_bytes")
    if isinstance(raw_thresh, int) and not isinstance(raw_thresh, bool) and raw_thresh > 0:
        threshold_bytes = raw_thresh
    elif (
        isinstance(raw_overlay.get("spool_threshold_bytes"), int)
        and not isinstance(raw_overlay.get("spool_threshold_bytes"), bool)
        and raw_overlay["spool_threshold_bytes"] > 0
    ):
        threshold_bytes = raw_overlay["spool_threshold_bytes"]
    else:
        threshold_bytes = DEFAULT_THRESHOLD_BYTES

    if isinstance(raw_overlay.get("host_supports_output_replacement"), bool):
        host_supports_output_replacement = raw_overlay["host_supports_output_replacement"]
    elif isinstance(jev_cfg.get("host_supports_output_replacement"), bool):
        host_supports_output_replacement = jev_cfg["host_supports_output_replacement"]
    else:
        host_supports_output_replacement = False

    if isinstance(raw_overlay.get("host_replacement_acknowledged"), bool):
        host_replacement_acknowledged = raw_overlay["host_replacement_acknowledged"]
    elif isinstance(jev_cfg.get("host_replacement_acknowledged"), bool):
        host_replacement_acknowledged = jev_cfg["host_replacement_acknowledged"]
    elif isinstance(jev_cfg.get("host_acknowledged_replacement"), bool):
        host_replacement_acknowledged = jev_cfg["host_acknowledged_replacement"]
    else:
        host_replacement_acknowledged = False

    if isinstance(raw_overlay.get("allow_unreplaced_spool_jev"), bool):
        allow_unreplaced_spool_jev = raw_overlay["allow_unreplaced_spool_jev"]
    elif isinstance(jev_cfg.get("allow_unreplaced_spool_jev"), bool):
        allow_unreplaced_spool_jev = jev_cfg["allow_unreplaced_spool_jev"]
    else:
        allow_unreplaced_spool_jev = False

    configured = (
        transport is not None
        or (
            jev_adapter is not None
            and callable(getattr(jev_adapter, "is_configured", None))
            and bool(jev_adapter.is_configured())
        )
    )
    w105j_ok = (
        transport is not None
        or (jev_adapter is not None and hasattr(jev_adapter, "compute_judgment_cache_key"))
    )

    if not enabled:
        live, reason = False, "jev_disabled"
    elif not hook_enabled:
        live, reason = False, "hook_disabled"
    elif not host_supports_output_replacement and not allow_unreplaced_spool_jev:
        live, reason = False, "host_replacement_unverified"
    elif not configured:
        live, reason = False, "jev_not_configured"
    elif not w105j_ok:
        live, reason = False, "w105j_gate_missing"
    else:
        live, reason = True, "live_enabled"

    budget_cfg: dict[str, Any] = {}
    if isinstance(jev_cfg.get("budget"), Mapping):
        budget_cfg.update(jev_cfg["budget"])
    if isinstance(raw_overlay.get("budget"), Mapping):
        budget_cfg.update(raw_overlay["budget"])
    max_tiles = _coerce_positive_int(
        budget_cfg.get("max_tiles_per_call"),
        DEFAULT_JEV_BUDGET_TILES,
        MAX_JEV_BUDGET_TILES,
    )
    max_input_bytes = _coerce_positive_int(
        budget_cfg.get("max_input_bytes"),
        DEFAULT_JEV_BUDGET_INPUT_BYTES,
        MAX_JEV_BUDGET_INPUT_BYTES,
    )
    timeout_s = _coerce_float_range(
        budget_cfg.get("timeout_s"),
        MAX_JEV_BUDGET_TIMEOUT_S,
        0.1,
        MAX_JEV_BUDGET_TIMEOUT_S,
    )
    model = str(jev_cfg.get("model") or budget_cfg.get("model") or _default_jev_model_slug())

    budget: Any | None = None
    budget_cls = getattr(jev_tile_search, "SearchBudget", None) if jev_tile_search is not None else None
    if budget_cls is not None:
        try:
            sig = inspect.signature(budget_cls)
            params = sig.parameters
            kwargs: dict[str, Any] = {}
            if "max_tiles_per_call" in params:
                kwargs["max_tiles_per_call"] = max_tiles
            elif "max_requests" in params:
                kwargs["max_requests"] = max_tiles
            if "max_input_bytes" in params:
                kwargs["max_input_bytes"] = max_input_bytes
            elif "max_tokens" in params:
                kwargs["max_tokens"] = max(1, (max_input_bytes + 3) // 4)
            if "timeout_s" in params:
                kwargs["timeout_s"] = timeout_s
            elif "max_seconds" in params:
                kwargs["max_seconds"] = timeout_s
            if "max_retries" in params and "max_retries" in budget_cfg:
                kwargs["max_retries"] = _coerce_nonneg_int(budget_cfg["max_retries"], 1, 10)
            if "verify_order" in params and "verify_order" in budget_cfg:
                kwargs["verify_order"] = bool(budget_cfg["verify_order"])
            budget = budget_cls(**kwargs)
            if not hasattr(budget, "max_tiles_per_call"):
                setattr(budget, "max_tiles_per_call", max_tiles)
            if not hasattr(budget, "max_input_bytes"):
                setattr(budget, "max_input_bytes", max_input_bytes)
            if not hasattr(budget, "timeout_s"):
                setattr(budget, "timeout_s", timeout_s)
        except Exception:
            budget = None

    return {
        "live": live,
        "hook_enabled": hook_enabled,
        "host_supports_output_replacement": host_supports_output_replacement,
        "host_replacement_acknowledged": host_replacement_acknowledged,
        "allow_unreplaced_spool_jev": allow_unreplaced_spool_jev,
        "budget": budget,
        "max_input_bytes": max_input_bytes,
        "model": model,
        "caller_scope": "hook:tool_output_filter",
        "reason": reason,
        "threshold_bytes": threshold_bytes,
    }


_OUTAGE_FALLBACK_REASONS: frozenset[str] = frozenset({
    "offline_deterministic",
    "jev_unavailable",
    "missing_api_key",
    "timeout",
    "unavailable",
    "budget_exhausted",
    "partial_failure",
    "all_tiles_failed",
    "degraded",
    "error",
    "http_429",
    "http_529",
})


def _extract_search_coverage(search_res: Any) -> tuple[dict[str, Any], list[str]]:
    """Defensively extract tile coverage and failure reasons from `search_res`."""
    tiles_total = getattr(search_res, "tiles_total", None)
    if not isinstance(tiles_total, int) or isinstance(tiles_total, bool):
        tiles_total = None

    tiles_succeeded = getattr(search_res, "tiles_succeeded", None)
    if not isinstance(tiles_succeeded, int) or isinstance(tiles_succeeded, bool):
        tiles_succeeded = None

    tiles_failed = getattr(search_res, "tiles_failed", None)
    if not isinstance(tiles_failed, int) or isinstance(tiles_failed, bool):
        raw_failed = getattr(search_res, "failed_tiles", None)
        if isinstance(raw_failed, int) and not isinstance(raw_failed, bool):
            tiles_failed = raw_failed
        elif isinstance(raw_failed, Sequence) and not isinstance(raw_failed, (str, bytes)):
            tiles_failed = len(raw_failed)
        else:
            tiles_failed = None

    partial_coverage = bool(getattr(search_res, "partial_coverage", False))
    if (
        isinstance(tiles_succeeded, int)
        and isinstance(tiles_failed, int)
        and tiles_succeeded > 0
        and tiles_failed > 0
    ):
        partial_coverage = True

    if tiles_total is None and isinstance(tiles_succeeded, int) and isinstance(tiles_failed, int):
        tiles_total = tiles_succeeded + tiles_failed

    raw_reasons = getattr(search_res, "failure_reasons", None)
    if not raw_reasons:
        raw_reasons = getattr(search_res, "failed_reasons", None)
    failure_reasons: list[str] = []
    if isinstance(raw_reasons, str):
        failure_reasons = _unique_capped([raw_reasons], cap=6)
    elif isinstance(raw_reasons, Sequence) and not isinstance(raw_reasons, (str, bytes)):
        failure_reasons = _unique_capped([str(r) for r in raw_reasons], cap=6)
    elif isinstance(raw_reasons, Mapping):
        failure_reasons = _unique_capped([f"{k}:{v}" for k, v in raw_reasons.items()], cap=6)

    coverage = {
        "tiles_total": tiles_total,
        "tiles_succeeded": tiles_succeeded,
        "tiles_failed": tiles_failed,
        "partial_coverage": partial_coverage,
    }
    return coverage, failure_reasons


def classify_keep_filter(
    raw_text: str,
    *,
    spool_path: str,
    receipts: Mapping[str, Any],
    opener: Callable[..., Any] | None = None,
    live: bool | None = None,
    budget: Any | None = None,
    model: str | None = None,
    transport: Any | None = None,
    caller_scope: str | None = None,
) -> dict[str, Any]:
    """Stage-1 System-1 keep-filter reusing ``jev_tile_search.search_haystack``."""
    criteria_map = {
        "failure_root_cause": "Does this text contain a failure root cause or failing assertion?",
        "binding_decision_or_sha": "Does this text contain a binding decision, commit SHA, or PR URL?",
        "is_dead_end_noise": "Is this text primarily dead-end noise or repetitive logs?",
        "security_or_secret_risk": "Does this text reveal a security issue or leaked secret?",
    }
    query = " ".join(DEFAULT_KEEP_CRITERIA)
    has_failure = bool(receipts.get("failing_assertions")) or (
        receipts.get("exit_code") not in (None, 0)
    )
    has_binding = bool(receipts.get("shas") or receipts.get("pr_urls"))
    has_secret = bool(receipts.get("has_secret_risk"))

    input_truncated_by_budget = False

    def _offline_fallback(fallback_reason: str, failure_reasons: list[str] | None = None) -> dict[str, Any]:
        eff_reasons = list(failure_reasons or ())
        if input_truncated_by_budget and "input_truncated_to_max_input_bytes" not in eff_reasons:
            eff_reasons.append("input_truncated_to_max_input_bytes")
        if has_secret:
            fb_action = "keep_verbatim"
        elif has_failure or has_binding or bool(eff_reasons):
            fb_action = "compress_to_receipt"
        else:
            fb_action = "evict_to_graveyard"
        return {
            "action": fb_action,
            "scores": {"top_citation_score": 0.0},
            "citations": [],
            "source": "offline_deterministic",
            "fallback_reason": fallback_reason,
            "coverage": {
                "tiles_total": None,
                "tiles_succeeded": 0,
                "tiles_failed": None,
                "partial_coverage": bool(input_truncated_by_budget),
            },
            "failure_reasons": eff_reasons,
        }

    search_fn = getattr(jev_tile_search, "search_haystack", None) if jev_tile_search is not None else None
    if not callable(search_fn):
        reasons = ["jev_tile_search_unavailable"]
        load_err = _SCRIPT_LOAD_ERRORS.get("jev_tile_search")
        if load_err:
            reasons.append(load_err)
        return _offline_fallback("jev_unavailable", reasons)

    search_kwargs: dict[str, Any] = {
        "path": spool_path,
        "criteria": criteria_map,
        "budget": budget,
        "opener": opener,
        "live": live,
        "top_k": 3,
    }
    try:
        search_params = inspect.signature(search_fn).parameters
    except (TypeError, ValueError):
        search_params = {}
    if model is not None and "model" in search_params:
        search_kwargs["model"] = model
    if transport is not None and "transport" in search_params:
        search_kwargs["transport"] = transport
    if caller_scope is not None and "caller_scope" in search_params:
        search_kwargs["caller_scope"] = caller_scope

    search_text = raw_text
    input_truncated_by_budget = False
    raw_max_bytes = getattr(budget, "max_input_bytes", None) if budget is not None else None
    if isinstance(raw_max_bytes, int) and not isinstance(raw_max_bytes, bool) and raw_max_bytes > 0:
        encoded_raw = raw_text.encode("utf-8", errors="replace")
        if len(encoded_raw) > raw_max_bytes:
            search_text = encoded_raw[:raw_max_bytes].decode("utf-8", errors="ignore")
            input_truncated_by_budget = True

    box: dict[str, Any] = {}

    def _run_search() -> None:
        try:
            box["result"] = search_fn(search_text, query, **search_kwargs)
        except Exception as exc:
            box["exc"] = exc

    worker = threading.Thread(target=_run_search, name="jev-keep-filter", daemon=True)
    worker.start()
    worker.join(timeout=MAX_JEV_THREAD_JOIN_S)
    if worker.is_alive():
        return _offline_fallback("timeout", ["timeout"])
    if "exc" in box:
        exc = box["exc"]
        reason_tok = "timeout" if isinstance(exc, TimeoutError) else "error"
        return _offline_fallback(reason_tok, [type(exc).__name__])
    search_res = box.get("result")
    if search_res is None:
        return _offline_fallback("error", ["empty_search_result"])

    citations = [c.format() for c in search_res.citations]
    top_score = search_res.citations[0].score if search_res.citations else 0.0
    fallback_reason = getattr(search_res, "fallback_reason", None)
    status = getattr(search_res, "status", None)
    coverage, failure_reasons = _extract_search_coverage(search_res)
    if input_truncated_by_budget:
        coverage["partial_coverage"] = True
        if "input_truncated_to_max_input_bytes" not in failure_reasons:
            failure_reasons.append("input_truncated_to_max_input_bytes")
    tiles_succeeded = coverage["tiles_succeeded"]
    tiles_failed = coverage["tiles_failed"]
    partial_coverage = coverage["partial_coverage"]

    is_total_loss = (
        isinstance(tiles_failed, int)
        and tiles_failed > 0
        and (tiles_succeeded == 0 or tiles_succeeded is None)
    )
    has_outage_reason = fallback_reason in _OUTAGE_FALLBACK_REASONS or (
        isinstance(fallback_reason, str)
        and any(tok in fallback_reason.lower() for tok in ("timeout", "unavailable", "fail", "error", "429", "529"))
    )
    is_degraded_status = status in ("degraded", "error")
    has_live_partial_success = (
        status == "ok"
        and isinstance(tiles_succeeded, int)
        and tiles_succeeded > 0
        and partial_coverage
        and bool(search_res.citations)
    )
    is_offline = (
        status == "fallback"
        or is_degraded_status
        or is_total_loss
        or (has_outage_reason and not has_live_partial_success)
        or (status == "no_match" and fallback_reason not in (None, "abstained_low_relevance"))
    )
    source = "offline_deterministic" if is_offline else "jev"

    has_tile_failure = bool(isinstance(tiles_failed, int) and tiles_failed > 0) or bool(failure_reasons)

    if has_secret:
        action = "keep_verbatim"
    elif source == "jev":
        if partial_coverage and has_failure:
            action = "keep_verbatim"
        elif partial_coverage or has_tile_failure:
            action = "compress_to_receipt"
        elif search_res.abstained or top_score < 0.25:
            action = "evict_to_graveyard"
        elif has_failure or top_score >= 0.85:
            action = "keep_verbatim"
        else:
            action = "compress_to_receipt"
    elif is_degraded_status or is_total_loss:
        action = "keep_verbatim" if has_failure else "compress_to_receipt"
    else:
        if has_failure or has_binding or has_tile_failure or is_total_loss:
            action = "compress_to_receipt"
        else:
            action = "evict_to_graveyard"

    return {
        "action": action,
        "scores": {"top_citation_score": round(float(top_score), 4)},
        "citations": citations,
        "source": source,
        "fallback_reason": search_res.fallback_reason,
        "coverage": coverage,
        "failure_reasons": failure_reasons,
    }


def _build_receipt_card(
    *,
    action: str,
    spool_path: str,
    original_bytes: int,
    receipts: Mapping[str, Any],
    citations: Sequence[str],
    summary: str | None = None,
    coverage: Mapping[str, Any] | None = None,
    failure_reasons: Sequence[str] = (),
) -> str:
    """Build a compact ~600B receipt card guaranteed <= TARGET_CARD_MAX_BYTES."""
    parts = [
        f"[SPOOL RECEIPT] action={action} orig={original_bytes}B",
        f"spool={spool_path}",
    ]
    if receipts.get("exit_code") is not None:
        parts.append(f"exit={receipts['exit_code']}")
    if isinstance(coverage, Mapping):
        t_tot = coverage.get("tiles_total")
        t_ok = coverage.get("tiles_succeeded")
        t_fail = coverage.get("tiles_failed")
        is_part = bool(coverage.get("partial_coverage"))
        if t_tot is not None or t_fail:
            cov_lbl = f"{t_ok if t_ok is not None else '?'}/{t_tot if t_tot is not None else '?'}"
            if is_part:
                cov_lbl += "(partial)"
            parts.append(f"cov={cov_lbl}")
    if failure_reasons:
        parts.append(f"fail_reasons={','.join(str(r) for r in failure_reasons[:2])[:80]}")
    if receipts.get("shas"):
        parts.append(f"shas={','.join(receipts['shas'][:3])}")
    if receipts.get("pr_urls"):
        parts.append(f"pr={receipts['pr_urls'][0]}")
    if receipts.get("failing_assertions"):
        parts.append(f"fail={receipts['failing_assertions'][0][:120]}")
    if citations:
        parts.append(f"cites={','.join(citations[:3])}")
    if summary:
        parts.append(f"summary={summary.strip()[:160]}")

    card = " | ".join(parts)
    encoded = card.encode("utf-8")
    if len(encoded) > TARGET_CARD_MAX_BYTES:
        card = encoded[: TARGET_CARD_MAX_BYTES - 3].decode("utf-8", errors="ignore") + "..."
    return card


def _append_jsonl(path: str | Path, record: Mapping[str, Any]) -> None:
    _env.append_jsonl_locked(Path(path), dict(record))


def _check_or_claim_receipt(
    spool_dir: Path,
    sha256_hex: str,
) -> tuple[bool, Mapping[str, Any] | None]:
    """Check whether a content-addressed receipt already exists for ``sha256_hex``."""
    exists, existing = _env.check_or_claim_receipt(spool_dir, sha256_hex, receipt=None)
    return bool(exists), existing if isinstance(existing, Mapping) else None


def record_spool_reread_label(
    spool_sha256: str,
    *,
    was_reread: bool,
    predicted_action: str = "compress_to_receipt",
    predicted_prob: float | None = None,
    ledger_path: str | Path | None = None,
) -> dict[str, Any]:
    """Record free ground-truth Brier calibration label from spool-reread signal.

    If the agent never re-reads the raw spool file, implicit ``correct = 1``.
    If the agent had to re-read the spool file, implicit ``correct = 0``.
    """
    resolved_ledger = Path(ledger_path) if ledger_path is not None else _resolve_default_ledger_path()
    correct = 0 if was_reread else 1
    entry: dict[str, Any] = {
        "ts": _utc_now(),
        "event": "spool_reread_calibration",
        "spool_sha256": spool_sha256,
        "predicted_action": predicted_action,
        "was_reread": bool(was_reread),
        "correct": correct,
    }
    if predicted_prob is not None:
        p = max(0.0, min(1.0, float(predicted_prob)))
        entry["predicted_prob"] = round(p, 4)
        entry["brier_error"] = round((p - float(correct)) ** 2, 6)
    _append_jsonl(resolved_ledger, entry)
    return entry


def _project_context_membrane(
    raw_text: str,
    consumer_role: str | None,
) -> dict[str, Any] | None:
    """Removed context_membrane projection hook (returns None)."""
    del raw_text, consumer_role
    return None


def filter_tool_output(
    raw_text: str,
    *,
    threshold_bytes: int = 4096,
    spool_dir: str | Path | None = None,
    ledger_path: str | Path | None = None,
    opener: Callable[..., Any] | None = None,
    live: bool | None = None,
    budget: Any | None = None,
    model: str | None = None,
    transport: Any | None = None,
    caller_scope: str | None = None,
    llm_summarizer: Callable[[str, Mapping[str, Any]], str] | None = None,
    log_ledger: bool = True,
    reason: str | None = None,
    host_supports_output_replacement: bool = False,
    host_replacement_acknowledged: bool = False,
    consumer_role: str | None = None,
) -> dict[str, Any]:
    """Filter oversized tool output into a lossless spool + compact receipt card."""
    resolved_spool_dir = Path(spool_dir) if spool_dir is not None else _resolve_default_spool_dir()
    resolved_ledger_path = Path(ledger_path) if ledger_path is not None else _resolve_default_ledger_path()
    if resolved_spool_dir is None or resolved_ledger_path is None:
        return {
            "spooled": False,
            "host_replaced": False,
            "jev_calls": 0,
            "bytes_saved_verified": 0,
            "text": raw_text,
            "bytes": len(raw_text.encode("utf-8")),
            "verdict": "passthrough",
            "reason": "plugin_dir_refused",
            "spool_bytes": len(raw_text.encode("utf-8")),
            "threshold_bytes": threshold_bytes,
            "live": False,
        }
    if (
        _is_plugin_install_dir(resolved_spool_dir)
        or _is_plugin_install_dir(resolved_spool_dir.parent)
        or _is_plugin_install_dir(resolved_ledger_path)
        or _is_plugin_install_dir(resolved_ledger_path.parent)
    ):
        return {
            "spooled": False,
            "host_replaced": False,
            "jev_calls": 0,
            "bytes_saved_verified": 0,
            "text": raw_text,
            "bytes": len(raw_text.encode("utf-8")),
            "verdict": "passthrough",
            "reason": "plugin_dir_refused",
            "spool_bytes": len(raw_text.encode("utf-8")),
            "threshold_bytes": threshold_bytes,
            "live": False,
        }

    original_bytes = len(raw_text.encode("utf-8"))
    if original_bytes <= threshold_bytes:
        passthrough_out: dict[str, Any] = {
            "spooled": False,
            "host_replaced": False,
            "jev_calls": 0,
            "bytes_saved_verified": 0,
            "text": raw_text,
            "bytes": original_bytes,
            "verdict": "passthrough",
            "reason": "below_threshold",
            "spool_bytes": original_bytes,
            "threshold_bytes": threshold_bytes,
            "live": bool(live) if live is not None else False,
        }
        if consumer_role is not None:
            proj = _project_context_membrane(raw_text, consumer_role)
            if proj is not None:
                passthrough_out["membrane_projection"] = proj
        return passthrough_out

    spool_path, digest = write_spool(raw_text, spool_dir=resolved_spool_dir)
    receipt_path = resolved_spool_dir / f"{digest}.json"
    try:
        already_exists, cached = _check_or_claim_receipt(resolved_spool_dir, digest)
        if already_exists and isinstance(cached, Mapping) and "card" in cached and "action" in cached:
            cached_out = dict(cached)
            cached_out["dedup_skipped"] = True
            cached_out["spooled"] = True
            cached_out["jev_calls"] = 0
            cached_out["host_replaced"] = False
            cached_out["bytes_saved_verified"] = 0
            cached_out["llm_used"] = False
            cached_out.setdefault("spool_path", str(spool_path))
            cached_out.setdefault("sha256", digest)
            cached_out.setdefault("verdict", cached_out["action"])
            cached_out.setdefault("reason", "dedup_skipped")
            cached_out.setdefault("spool_bytes", original_bytes)
            cached_out.setdefault("original_bytes", original_bytes)
            cached_out.setdefault("threshold_bytes", threshold_bytes)
            cached_out.setdefault("live", bool(live) if live is not None else False)
            cached_out.pop("membrane_projection", None)
            if consumer_role is not None:
                proj = _project_context_membrane(raw_text, consumer_role)
                if proj is not None:
                    cached_out["membrane_projection"] = proj
            return cached_out
    except Exception as exc:
        print(
            f"[tool_output_spooled_filter] receipt dedup check failed: {_env.redact_secret_text(str(exc))}",
            file=sys.stderr,
        )

    receipts = extract_deterministic_receipts(raw_text)

    effective_live = live
    if (
        effective_live is None
        and opener is None
        and transport is None
        and not host_supports_output_replacement
    ):
        effective_live = False

    should_record_observer = (
        effective_live is True
        or (
            effective_live is None
            and (
                opener is not None
                or (
                    jev_adapter is not None
                    and callable(getattr(jev_adapter, "is_configured", None))
                    and bool(jev_adapter.is_configured())
                )
            )
        )
    )
    ops_dir = resolved_ledger_path.parent
    eligible_entry: Mapping[str, Any] | None = None
    if should_record_observer and org_vitals is not None:
        record_eligible_fn = getattr(org_vitals, "record_eligible_event", None)
        if callable(record_eligible_fn):
            try:
                recorded = record_eligible_fn(
                    event_id=f"tool_output_filter:{digest}",
                    revision=1,
                    deadline_s=60.0,
                    ops_dir=ops_dir,
                    source="organic",
                    metadata={"original_bytes": original_bytes, "spool_sha256": digest},
                )
                if isinstance(recorded, Mapping):
                    eligible_entry = recorded
            except Exception:
                eligible_entry = None

    keep = classify_keep_filter(
        raw_text,
        spool_path=str(spool_path),
        receipts=receipts,
        opener=opener,
        live=effective_live,
        budget=budget,
        model=model,
        transport=transport,
        caller_scope=caller_scope,
    )
    action = keep["action"]

    if should_record_observer and keep.get("source") == "jev" and org_vitals is not None:
        witness_fn = getattr(org_vitals, "record_witnessed_event", None)
        if callable(witness_fn):
            try:
                witness_fn(
                    f"tool_output_filter:{digest}",
                    revision=1,
                    stage="witnessed_effect",
                    deadline=eligible_entry.get("deadline") if isinstance(eligible_entry, Mapping) else None,
                    ops_dir=ops_dir,
                    source="organic",
                    effect_witnessed=True,
                    valid_response=True,
                    consumer_decision=(action != "evict_to_graveyard"),
                    metadata={"coverage": keep.get("coverage"), "action": action},
                )
            except Exception:
                pass

    if keep.get("source") == "jev":
        _append_capability_ledger_event(
            ops_dir,
            "s1_jev",
            kind="s1_jev",
            outcome="ok",
            detail={"action": action, "original_bytes": original_bytes, "spool_sha256": digest},
        )

    # Stage 2: Fast LLM summarizer runs ONLY on spans flagged compress_to_receipt,
    # or embedded Rev-65 semantic log spooler on >=4KB outputs (strictly fail-open).
    llm_used = False
    summary: str | None = None
    semantic_engine: str | None = None
    semantic_digest: str | None = None
    if action == "compress_to_receipt" and llm_summarizer is not None:
        summary = llm_summarizer(raw_text, receipts)
        llm_used = True
    elif original_bytes >= DEFAULT_THRESHOLD_BYTES and os.environ.get("FRACTALPUS_DISABLE_EMBEDDED_LLM", "").strip().lower() not in (
        "1", "true", "yes", "on"
    ):
        try:
            acc = _load_hook_accelerators()
            fn = getattr(acc, "summarize_spooled_output", None) if acc is not None else None
            if callable(fn):
                sem_res = fn(
                    raw_text,
                    spool_path=str(spool_path),
                    threshold_bytes=DEFAULT_THRESHOLD_BYTES,
                    cache_dir=resolved_spool_dir,
                )
                if isinstance(sem_res, Mapping):
                    semantic_engine = str(sem_res.get("engine") or "")
                    semantic_digest = str(sem_res.get("digest") or "")
                    if semantic_engine == "embedded_s2_deepseek_v4_1_1214" and semantic_digest:
                        summary = semantic_digest
                        llm_used = True
                        _append_capability_ledger_event(
                            ops_dir,
                            "s2_deepseek_floor",
                            kind="s2_deepseek_floor",
                            outcome="ok",
                            detail={
                                "engine": semantic_engine,
                                "original_bytes": original_bytes,
                                "spool_sha256": digest,
                                "cache_hit": bool(sem_res.get("cache_hit")),
                            },
                        )
        except Exception:
            pass

    card = _build_receipt_card(
        action=action,
        spool_path=str(spool_path),
        original_bytes=original_bytes,
        receipts=receipts,
        citations=keep["citations"],
        summary=summary,
        coverage=keep.get("coverage"),
        failure_reasons=keep.get("failure_reasons") or (),
    )
    card_bytes = len(card.encode("utf-8"))
    host_replaced = bool(host_supports_output_replacement and host_replacement_acknowledged)
    jev_calls = 1 if keep.get("source") == "jev" else 0
    bytes_saved_verified = max(0, original_bytes - card_bytes) if host_replaced else 0

    if log_ledger:
        _append_jsonl(
            resolved_ledger_path,
            {
                "ts": _utc_now(),
                "event": "spool_filter_prediction",
                "spool_sha256": digest,
                "action": action,
                "source": keep["source"],
                "original_bytes": original_bytes,
                "card_bytes": card_bytes,
                "host_replaced": host_replaced,
                "jev_calls": jev_calls,
                "bytes_saved_verified": bytes_saved_verified,
                "llm_used": llm_used,
                "coverage": keep.get("coverage"),
                "failure_reasons": keep.get("failure_reasons") or [],
            },
        )

    result = {
        "spooled": True,
        "host_replaced": host_replaced,
        "jev_calls": jev_calls,
        "bytes_saved_verified": bytes_saved_verified,
        "spool_path": str(spool_path),
        "sha256": digest,
        "action": action,
        "verdict": action,
        "reason": reason or "spooled",
        "spool_bytes": original_bytes,
        "threshold_bytes": threshold_bytes,
        "live": bool(live) if live is not None else (keep["source"] == "jev"),
        "receipts": receipts,
        "card": card,
        "card_bytes": card_bytes,
        "original_bytes": original_bytes,
        "source": keep["source"],
        "citations": keep["citations"],
        "llm_used": llm_used,
        "semantic_engine": semantic_engine,
        "semantic_digest": semantic_digest,
        "coverage": keep.get("coverage"),
        "failure_reasons": keep.get("failure_reasons") or [],
    }
    try:
        # Persist role-agnostic receipt so cached hits never leak one consumer's projection.
        _env.atomic_write_json(receipt_path, result)
    except Exception as exc:
        print(
            f"[tool_output_spooled_filter] failed to persist receipt: {_env.redact_secret_text(str(exc))}",
            file=sys.stderr,
        )
    if consumer_role is not None:
        proj = _project_context_membrane(raw_text, consumer_role)
        if proj is not None:
            result["membrane_projection"] = proj
    return result


def _extract_raw_output(payload: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """Extract tool output text and optional cwd via ``_hook_envelope.parse_hook_event``."""
    event = _env.parse_hook_event(dict(payload))
    cwd = getattr(event, "cwd", None)
    if not isinstance(cwd, str) or not cwd.strip():
        raw_cwd = payload.get("cwd")
        cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd.strip() else None

    raw_output: Any = None
    for attr in ("tool_output", "tool_result"):
        val = getattr(event, attr, None)
        if val is not None:
            raw_output = val
            break
    if raw_output is None:
        for key in ("toolResult", "tool_result", "tool_output", "tool_response", "output", "result", "response"):
            val = payload.get(key)
            if val is not None:
                raw_output = val
                break
    if raw_output is None:
        return None, cwd

    if isinstance(raw_output, Mapping):
        stdout = raw_output.get("stdout")
        stderr = raw_output.get("stderr")
        if isinstance(stdout, str) and isinstance(stderr, str):
            joined = f"{stdout}\n{stderr}" if (stdout and stderr) else (stdout or stderr)
            return joined, cwd
        for nested_key in ("stdout", "stderr", "output", "result", "response", "text", "content"):
            nested = raw_output.get(nested_key)
            if isinstance(nested, str) and nested:
                return nested, cwd
        try:
            return json.dumps(dict(raw_output), ensure_ascii=False), cwd
        except (TypeError, ValueError):
            return str(raw_output), cwd

    if isinstance(raw_output, str):
        return raw_output, cwd
    try:
        return json.dumps(raw_output, ensure_ascii=False), cwd
    except (TypeError, ValueError):
        return str(raw_output), cwd


def handle_post_tool_use(
    payload: Mapping[str, Any],
    *,
    threshold_bytes: int | None = None,
    spool_dir: str | Path | None = None,
    ledger_path: str | Path | None = None,
    offline: bool = False,
    consumer_role: str | None = None,
) -> dict[str, Any] | None:
    """PostToolUse hook entrypoint called by ``hooks/post_tool_use.py``.

    Extracts text from common tool-response payload keys (including Antigravity
    ``toolResult``), skips payloads below configured ``spool_threshold_bytes``
    (default ``DEFAULT_THRESHOLD_BYTES``), and runs ``filter_tool_output`` when
    oversized. Never raises (fail-open).
    """
    if not isinstance(payload, Mapping):
        return None
    try:
        raw_text, cwd = _extract_raw_output(payload)
        if raw_text is None:
            return None
        ws_root = _resolve_workspace_root_from_payload(payload, start=cwd)
        repo_root = _find_repo_root(ws_root) if ws_root is not None else None
        settings = _resolve_live_filter_settings(repo_root=repo_root)
        effective_threshold = (
            int(threshold_bytes)
            if threshold_bytes is not None
            else int(settings.get("threshold_bytes", DEFAULT_THRESHOLD_BYTES))
        )
        if len(raw_text.encode("utf-8")) <= effective_threshold:
            return None
        effective_live = False if offline else settings["live"]
        effective_reason = "offline_flag" if offline else settings["reason"]
        effective_spool_dir = (
            Path(spool_dir)
            if spool_dir is not None
            else _resolve_default_spool_dir(ws_root, payload=payload)
        )
        effective_ledger_path = (
            Path(ledger_path)
            if ledger_path is not None
            else _resolve_default_ledger_path(ws_root, payload=payload)
        )
        if effective_spool_dir is None or effective_ledger_path is None:
            return None
        if (
            _is_plugin_install_dir(effective_spool_dir)
            or _is_plugin_install_dir(effective_spool_dir.parent)
            or _is_plugin_install_dir(effective_ledger_path)
            or _is_plugin_install_dir(effective_ledger_path.parent)
        ):
            return None
        payload_ack = payload.get("host_replacement_acknowledged")
        if not isinstance(payload_ack, bool):
            payload_ack = payload.get("host_acknowledged_replacement")
        host_replacement_acknowledged = (
            payload_ack
            if isinstance(payload_ack, bool)
            else bool(settings.get("host_replacement_acknowledged", False))
        )
        effective_consumer_role = consumer_role
        if effective_consumer_role is None:
            raw_role = payload.get("consumer_role")
            if isinstance(raw_role, str) and raw_role.strip():
                effective_consumer_role = raw_role.strip()
        return filter_tool_output(
            raw_text,
            threshold_bytes=effective_threshold,
            spool_dir=effective_spool_dir,
            ledger_path=effective_ledger_path,
            live=effective_live,
            budget=settings["budget"],
            model=settings["model"],
            caller_scope=settings["caller_scope"],
            reason=effective_reason,
            host_supports_output_replacement=bool(
                settings.get("host_supports_output_replacement", False)
            ),
            host_replacement_acknowledged=host_replacement_acknowledged,
            consumer_role=effective_consumer_role,
        )
    except Exception as exc:
        print(
            f"[tool_output_spooled_filter] fail-open error: {_env.redact_secret_text(str(exc))}",
            file=sys.stderr,
        )
        return None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tool_output_spooled_filter",
        description="Spool oversized tool output and emit a compact receipt card.",
    )
    parser.add_argument("--file", "-f", help="Optional input file (defaults to stdin)")
    parser.add_argument("--threshold-bytes", type=int, default=None)
    parser.add_argument("--spool-dir", default=None)
    parser.add_argument("--ledger-path", default=None)
    parser.add_argument("--offline", action="store_true", help="Force deterministic offline mode")
    parser.add_argument("--consumer-role", default=None, help="Optional context membrane consumer role")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.file:
        raw_text = Path(args.file).read_text(encoding="utf-8-sig", errors="replace")
    else:
        raw_text = sys.stdin.read()
        if raw_text.startswith("\ufeff"):
            raw_text = raw_text[1:]

    if not raw_text or not raw_text.strip():
        return 0

    try:
        parsed = json.loads(raw_text)
        payload: Mapping[str, Any] = parsed if isinstance(parsed, Mapping) else {"tool_output": raw_text}
    except (json.JSONDecodeError, ValueError):
        payload = {"tool_output": raw_text}

    call_kwargs: dict[str, Any] = {}
    if args.threshold_bytes is not None:
        call_kwargs["threshold_bytes"] = args.threshold_bytes
    if args.spool_dir is not None:
        call_kwargs["spool_dir"] = args.spool_dir
    if args.ledger_path is not None:
        call_kwargs["ledger_path"] = args.ledger_path
    if args.offline:
        call_kwargs["offline"] = True
    if getattr(args, "consumer_role", None):
        call_kwargs["consumer_role"] = args.consumer_role

    result = handle_post_tool_use(payload, **call_kwargs)
    if result is not None:
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
