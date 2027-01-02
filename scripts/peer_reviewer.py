"""Unified Peer Reviewer Abstraction for Fractalpus.

Provides cross-family programmatic peer review consultation (Claude Code / Codex Astra)
at high-leverage architectural, PR review, security/concurrency, and root-cause forensics
boundaries.

Guarantees:
  1. Provider selection: auto | claude-code | codex (with claude_code alias normalized).
  2. Graceful degradation: never crash or block if disabled or CLI is unavailable.
  3. Anti-slop hard cap: max_passes_per_pr = 1 enforced via .ops/peer_review_ledger.jsonl.
  4. Blast-radius / doc-only gating: doc-only diffs are skipped; high-blast-radius
     and non-doc diffs run Pass-1 review regardless of file count.
  5. Clean config separation: configured in .ops/fractalpus.json (never touches banned_models).
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import importlib
import importlib.util as _importlib_util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

_THIS_DIR = Path(__file__).resolve().parent

# Fallback defaults if config_loader is unavailable
_DEFAULT_CONFIG = {
    "max_passes_per_pr": 1,
    "auto_leverage_when_enabled": True,
    "codex": {
        "enabled": False,
        "cli": "codex",
        "default_model": None,
        "effort": "auto",
    },
    "claude_code": {
        "enabled": False,
        "cli": "claude",
        "default_model": None,
        "effort": "auto",
    },
}

_DOC_ONLY_SUFFIXES: frozenset[str] = frozenset({".md", ".txt", ".rst"})
_DOCS_DIR_SUFFIXES: frozenset[str] = frozenset({".md", ".txt", ".rst", ".adoc"})

_HIGH_BLAST_RADIUS_PREFIXES: tuple[str, ...] = (
    "hooks/",
    "fractalpus/hooks/",
    "fractalpus-native/hooks/",
    "fractalpus-native/",
    "fractalpus/bus/",
    ".github/workflows/",
    "fractalpus/",
    "scripts/",
)
_HIGH_BLAST_RADIUS_EXACT: frozenset[str] = frozenset({"scripts/org_bus.py"})
_HIGH_BLAST_RADIUS_KEYWORDS: tuple[str, ...] = (
    "safety",
    "guard",
    "secret",
    "auth",
    "sandbox",
    "redaction",
    "kill_switch",
)


def _normalize_diff_path(path: str) -> str:
    norm = str(path).strip().replace("\\", "/").lower()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _is_excluded_diff_path(path: str) -> bool:
    """Return True if path is an internal ops/git/lock artifact excluded from peer review."""
    norm = _normalize_diff_path(path)
    if not norm:
        return False
    return (
        norm in {".ops", ".git"}
        or norm.startswith((".ops/", ".git/"))
        or norm.endswith(".lock")
    )


def _filter_diff_text(diff_text: str) -> str:
    """Strip unified diff sections belonging to excluded paths (.ops/, .git/, *.lock)."""
    if not diff_text:
        return ""
    kept_sections: list[str] = []
    current_lines: list[str] = []
    skip_current = False
    for line in diff_text.splitlines(keepends=True):
        if line.startswith("diff --git "):
            if current_lines and not skip_current:
                kept_sections.append("".join(current_lines))
            current_lines = [line]
            skip_current = False
            parts = line.strip().split()
            if len(parts) >= 4:
                a_path = parts[2].removeprefix("a/")
                b_path = parts[3].removeprefix("b/")
                if _is_excluded_diff_path(a_path) or _is_excluded_diff_path(b_path):
                    skip_current = True
        else:
            current_lines.append(line)
    if current_lines and not skip_current:
        kept_sections.append("".join(current_lines))
    return "".join(kept_sections)


def classify_diff_blast_radius(files: Sequence[str]) -> dict[str, Any]:
    """Classify changed files as doc-only and/or high-blast-radius.

    Returns {"is_doc_only": bool, "is_high_blast_radius": bool, "matched_reasons": list[str]}.
    """
    normalized = [_normalize_diff_path(f) for f in files if str(f).strip()]
    if not normalized:
        return {
            "is_doc_only": False,
            "is_high_blast_radius": False,
            "matched_reasons": [],
        }

    matched_reasons: list[str] = []
    seen_reasons: set[str] = set()

    def _add_reason(reason: str) -> None:
        if reason not in seen_reasons:
            seen_reasons.add(reason)
            matched_reasons.append(reason)

    for p in normalized:
        if p in _HIGH_BLAST_RADIUS_EXACT:
            _add_reason(f"exact:{p}")
        for prefix in _HIGH_BLAST_RADIUS_PREFIXES:
            if p.startswith(prefix):
                _add_reason(f"prefix:{prefix}")
                break
        for kw in _HIGH_BLAST_RADIUS_KEYWORDS:
            if kw in p:
                _add_reason(f"keyword:{kw}")

    is_high_blast_radius = bool(matched_reasons)
    is_doc_only = False if is_high_blast_radius else all(
        Path(p).suffix in _DOC_ONLY_SUFFIXES
        or (p.startswith("docs/") and Path(p).suffix in _DOCS_DIR_SUFFIXES)
        for p in normalized
    )

    return {
        "is_doc_only": is_doc_only,
        "is_high_blast_radius": is_high_blast_radius,
        "matched_reasons": matched_reasons,
    }

SUPPORTED_PROVIDERS = ("claude-code", "codex")
VALID_PROVIDER_INPUTS = ("auto", "claude-code", "claude_code", "claude", "codex")


def _load_sibling(name: str) -> Any | None:
    """Safely load a sibling module by name without bare ``from scripts`` imports or ``sys.path`` mutations."""
    try:
        sl_mod = importlib.import_module("scripts._sibling_loader")
        loader_fn = getattr(sl_mod, "load_sibling_module", None)
        if callable(loader_fn):
            return loader_fn(name)
    except Exception:
        pass

    try:
        return importlib.import_module(f"scripts.{name}")
    except ImportError:
        pass

    try:
        return importlib.import_module(name)
    except ImportError:
        pass

    file_path = _THIS_DIR / f"{name}.py"
    if file_path.is_file():
        spec = _importlib_util.spec_from_file_location(name, file_path)
        if spec and spec.loader:
            mod = _importlib_util.module_from_spec(spec)
            sys.modules.setdefault(name, mod)
            spec.loader.exec_module(mod)
            return mod

    return None


_DEFAULT_BANNED_MODEL_SUBSTRINGS: tuple[str, ...] = (
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "flash_lite",
    "flash-lite",
    "hydrogen",
)


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _sanitize_peer_reviewers_fallback(
    peer_reviewers: dict[str, Any],
    repo_root: Path,
) -> dict[str, Any]:
    """Pure-stdlib fallback matching ``fractalpus.capability_discovery.sanitize_peer_reviewers_metadata``."""
    out = copy.deepcopy(peer_reviewers)
    subs: list[str] | None = None
    global_allow: set[str] = set()
    provider_allow: dict[str, set[str]] = {}

    def _norm_list(raw: Any) -> list[str]:
        if not isinstance(raw, (list, tuple, set)):
            return []
        return [s.strip().lower() for s in raw if isinstance(s, str) and s.strip()]

    for cfg_path in (
        _THIS_DIR.parent / "fractalpus.config.json",
        repo_root / "fractalpus.config.json",
        repo_root / ".ops" / "fractalpus.json",
    ):
        cfg = _read_json_dict(cfg_path)
        if "banned_models" not in cfg:
            continue
        bm = cfg.get("banned_models")
        if bm is None:
            continue
        if isinstance(bm, (list, tuple)):
            base = list(_DEFAULT_BANNED_MODEL_SUBSTRINGS) if subs is None else list(subs)
            for item in _norm_list(bm):
                if item not in base:
                    base.append(item)
            subs = base
            continue
        if not isinstance(bm, dict):
            continue
        mode = str(bm.get("mode") or "merge").strip().lower()
        if mode == "replace":
            subs = _norm_list(bm.get("universal_substrings"))
            global_allow.clear()
            provider_allow.clear()
        elif isinstance(bm.get("universal_substrings"), (list, tuple, set)):
            base = list(_DEFAULT_BANNED_MODEL_SUBSTRINGS) if subs is None else list(subs)
            if cfg_path == _THIS_DIR.parent / "fractalpus.config.json" and subs is None:
                base = []
            for item in _norm_list(bm.get("universal_substrings")):
                if item not in base:
                    base.append(item)
            subs = base
        raw_allow = bm.get("allow_overrides")
        if isinstance(raw_allow, (list, tuple, set)):
            global_allow.update(_norm_list(raw_allow))
        elif isinstance(raw_allow, dict):
            for k, v in raw_allow.items():
                key = str(k).strip().lower()
                if key == "*":
                    global_allow.update(_norm_list(v))
                elif key:
                    provider_allow.setdefault(key, set()).update(_norm_list(v))
        unban = set(_norm_list(bm.get("unban_substrings")))
        if unban:
            base = list(_DEFAULT_BANNED_MODEL_SUBSTRINGS) if subs is None else subs
            subs = [item for item in base if item not in unban]

    banned_subs = tuple(subs) if subs is not None else _DEFAULT_BANNED_MODEL_SUBSTRINGS
    if not banned_subs:
        return out

    def _scrub(name: str, entry: dict[str, Any]) -> None:
        if bool(entry.get("enabled")):
            return
        raw_model = entry.get("default_model")
        if not isinstance(raw_model, str):
            return
        model_low = raw_model.strip().lower()
        if not model_low or model_low in global_allow:
            return
        nk = name.strip().lower()
        for alias in (nk, nk.replace("-", "_"), nk.replace("_", "-")):
            if model_low in provider_allow.get(alias, set()):
                return
        if any(sub in model_low for sub in banned_subs):
            entry["default_model"] = None
            entry["default_model_scrubbed"] = True

    providers_map = out.get("providers")
    if isinstance(providers_map, dict):
        for p_name, p_info in providers_map.items():
            if isinstance(p_info, dict):
                _scrub(str(p_name), p_info)
    for k, v in out.items():
        if k != "providers" and isinstance(v, dict) and ("enabled" in v or "default_model" in v):
            _scrub(str(k), v)
    return out


def _sanitize_peer_reviewers(result: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    try:
        from fractalpus.capability_discovery import sanitize_peer_reviewers_metadata

        return sanitize_peer_reviewers_metadata(result, repo_root=repo_root)
    except Exception:
        return _sanitize_peer_reviewers_fallback(result, repo_root)


def _get_config_loader() -> Any | None:
    return _load_sibling("config_loader")


def _resolve_ssot_default_model(provider_key: str, *, cwd: Path | None = None) -> str | None:
    """Resolve SSOT default model slug from config_loader without duplicating literals."""
    cfg_loader = _get_config_loader()
    if cfg_loader is None:
        return None
    if provider_key == "codex" and hasattr(cfg_loader, "load_config"):
        try:
            loaded = cfg_loader.load_config(cwd or Path.cwd())
            if isinstance(loaded, dict):
                models_cfg = loaded.get("models")
                if isinstance(models_cfg, dict):
                    peer_sniper = models_cfg.get("peer_sniper")
                    if isinstance(peer_sniper, str) and peer_sniper.strip():
                        return peer_sniper.strip()
        except Exception:
            pass
    attr_name = (
        "MODEL_SLUG_CLAUDE_OPUS_4_6"
        if provider_key == "claude_code"
        else "MODEL_SLUG_GPT_5_3_CODEX"
        if provider_key == "codex"
        else None
    )
    if attr_name:
        val = getattr(cfg_loader, attr_name, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    fallback_defaults = getattr(cfg_loader, "_FALLBACK_DEFAULTS", None)
    if isinstance(fallback_defaults, dict):
        pr_cfg = fallback_defaults.get("peer_reviewers")
        if isinstance(pr_cfg, dict):
            prov = pr_cfg.get(provider_key)
            if isinstance(prov, dict):
                val = prov.get("default_model")
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return None


def _get_claude_portable() -> Any | None:
    return _load_sibling("invoke_claude_portable")


def _get_astra_portable() -> Any | None:
    return _load_sibling("invoke_astra_portable")


def normalize_provider(name: str) -> str:
    """Normalize provider name string to canonical 'auto', 'claude-code', or 'codex'.

    Normalizes 'claude_code' and 'claude' to 'claude-code'.
    Raises ValueError for unknown providers.
    """
    cleaned = (name or "").strip().lower()
    if cleaned in ("claude_code", "claude-code", "claude"):
        return "claude-code"
    if cleaned == "codex":
        return "codex"
    if cleaned == "auto":
        return "auto"
    raise ValueError(
        f"Unknown peer review provider: {name!r}. Expected 'auto', 'claude-code', or 'codex'."
    )


def _can_discover_codex() -> bool:
    """Check if codex CLI is discoverable via env var, PATH, or local app data."""
    env_p = os.environ.get("CODEX_CLI_PATH", "").strip()
    if env_p and Path(env_p).is_file():
        return True
    if shutil.which("codex"):
        return True
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        codex_bin_dir = Path(local_app_data) / "OpenAI" / "Codex" / "bin"
        if codex_bin_dir.is_dir():
            for p in codex_bin_dir.glob("*/codex.exe"):
                if p.is_file():
                    return True
    return False


def _can_discover_claude() -> bool:
    """Check if claude CLI is discoverable via invoke_claude_portable or fallback."""
    claude_mod = _get_claude_portable()
    if claude_mod is not None and hasattr(claude_mod, "discover_claude_cli"):
        try:
            if claude_mod.discover_claude_cli():
                return True
        except Exception:
            pass
    env_p = os.environ.get("CLAUDE_CLI_PATH", "").strip()
    if env_p and Path(env_p).is_file():
        return True
    if shutil.which("claude"):
        return True
    return False


def detect_peer_reviewers(cwd: Path | None = None) -> dict[str, Any]:
    """Detect configured peer review providers, binary availability, and caps.

    Returns:
    {
      "max_passes_per_pr": int,
      "auto_leverage_when_enabled": bool,
      "providers": {
        "codex": {
          "enabled": bool,
          "cli": str,
          "cli_available": bool,
          "available": bool,
          "default_model": str,
          "effort": str,
        },
        "claude_code": {
          "enabled": bool,
          "cli": str,
          "cli_available": bool,
          "available": bool,
          "default_model": str,
          "effort": str,
        },
      },
      "any_enabled": bool,
      "any_available": bool,
      "preferred_provider": str | None,
      "invoke_hint": str,
    }
    """
    eff_cwd = (cwd or Path.cwd()).resolve()
    cfg: dict[str, Any] = {}
    cfg_loader = _get_config_loader()
    if cfg_loader and hasattr(cfg_loader, "resolve_peer_reviewers_config"):
        try:
            cfg = cfg_loader.resolve_peer_reviewers_config(eff_cwd)
        except Exception:
            cfg = {}

    max_passes = int(cfg.get("max_passes_per_pr", _DEFAULT_CONFIG["max_passes_per_pr"]))
    auto_leverage = bool(cfg.get("auto_leverage_when_enabled", _DEFAULT_CONFIG["auto_leverage_when_enabled"]))

    codex_cfg = cfg.get("codex") if isinstance(cfg.get("codex"), dict) else {}
    claude_cfg = cfg.get("claude_code") if isinstance(cfg.get("claude_code"), dict) else {}

    # Codex info
    codex_enabled = bool(codex_cfg.get("enabled", _DEFAULT_CONFIG["codex"]["enabled"]))
    codex_cli = str(codex_cfg.get("cli", _DEFAULT_CONFIG["codex"]["cli"]))
    codex_direct = bool(shutil.which(codex_cli)) or (Path(codex_cli).is_file() and os.access(codex_cli, os.X_OK))
    codex_available = codex_direct or _can_discover_codex()
    codex_cli_available = codex_available
    codex_model = codex_cfg.get("default_model") or _resolve_ssot_default_model("codex", cwd=eff_cwd)
    codex_effort = str(codex_cfg.get("effort", _DEFAULT_CONFIG["codex"]["effort"]))

    # Claude Code info
    claude_enabled = bool(claude_cfg.get("enabled", _DEFAULT_CONFIG["claude_code"]["enabled"]))
    claude_cli = str(claude_cfg.get("cli", _DEFAULT_CONFIG["claude_code"]["cli"]))
    claude_binary_path: str | None = None
    claude_mod = _get_claude_portable()
    if claude_mod is not None and hasattr(claude_mod, "discover_claude_cli"):
        try:
            claude_binary_path = claude_mod.discover_claude_cli()
        except Exception:
            claude_binary_path = None
    if not claude_binary_path:
        claude_binary_path = shutil.which(claude_cli) or (
            claude_cli if Path(claude_cli).is_file() and os.access(claude_cli, os.X_OK) else None
        )
    claude_direct = bool(shutil.which(claude_cli)) or (Path(claude_cli).is_file() and os.access(claude_cli, os.X_OK))
    claude_available = bool(claude_binary_path) or claude_direct or _can_discover_claude()
    claude_cli_available = claude_available
    raw_repo_cfg = _read_json_dict(eff_cwd / ".ops" / "fractalpus.json")
    raw_peer_rev = raw_repo_cfg.get("peer_reviewers") if isinstance(raw_repo_cfg.get("peer_reviewers"), dict) else {}
    raw_repo_claude = raw_peer_rev.get("claude_code") if isinstance(raw_peer_rev.get("claude_code"), dict) else {}
    raw_claude_model = raw_repo_claude.get("default_model")
    claude_model = raw_claude_model.strip() if isinstance(raw_claude_model, str) and raw_claude_model.strip() else None
    claude_effort = str(claude_cfg.get("effort", _DEFAULT_CONFIG["claude_code"]["effort"]))

    providers = {
        "codex": {
            "enabled": codex_enabled,
            "cli": codex_cli,
            "cli_available": codex_cli_available,
            "available": codex_available,
            "default_model": codex_model,
            "effort": codex_effort,
        },
        "claude_code": {
            "enabled": claude_enabled,
            "cli": claude_cli,
            "cli_available": claude_cli_available,
            "available": claude_available,
            "binary_path": claude_binary_path,
            "consent_status": "granted" if claude_enabled else "unasked",
            "next_step": "already enabled" if claude_enabled else "fractalpus peer-review enable claude-code",
            "default_model": claude_model,
            "effort": claude_effort,
        },
    }

    any_enabled = any(p["enabled"] for p in providers.values())
    any_available = any(p["available"] for p in providers.values())

    preferred_provider: str | None = None
    if providers["claude_code"]["enabled"] and providers["claude_code"]["available"]:
        preferred_provider = "claude-code"
    elif providers["codex"]["enabled"] and providers["codex"]["available"]:
        preferred_provider = "codex"

    if preferred_provider:
        invoke_hint = f"fractalpus peer-review run --provider {preferred_provider}"
    elif any_available:
        avail_names = [k for k, v in providers.items() if v["available"]]
        hint_prov = "claude-code" if "claude_code" in avail_names else "codex"
        invoke_hint = f"fractalpus peer-review enable {hint_prov}"
    else:
        invoke_hint = "Install 'claude' or 'codex' CLI, then run: fractalpus peer-review enable claude-code"

    result = {
        "max_passes_per_pr": max_passes,
        "auto_leverage_when_enabled": auto_leverage,
        "providers": providers,
        "any_enabled": any_enabled,
        "any_available": any_available,
        "preferred_provider": preferred_provider,
        "invoke_hint": invoke_hint,
    }

    # Backward compatibility / convenient top-level provider access
    result["codex"] = providers["codex"]
    result["claude_code"] = providers["claude_code"]
    result["ok"] = True
    return _sanitize_peer_reviewers(result, eff_cwd)


def set_peer_reviewer_enabled(
    cwd: Path,
    provider: str,
    enabled: bool,
    model: str | None = None,
    effort: str | None = None,
) -> dict[str, Any]:
    """Update <cwd>/.ops/fractalpus.json with enabled state and optional model/effort.

    Creates .ops/fractalpus.json if missing, preserving existing keys cleanly.
    Returns the updated peer_reviewers detection dict.
    """
    eff_cwd = Path(cwd).resolve()
    norm = normalize_provider(provider)
    if norm == "auto":
        raise ValueError("Cannot set enabled status for provider 'auto'. Must be 'claude-code' or 'codex'.")
    provider_key = "claude_code" if norm == "claude-code" else "codex"

    config_path = eff_cwd / ".ops" / "fractalpus.json"
    data: dict[str, Any] = {}
    if config_path.is_file():
        try:
            raw_text = config_path.read_text(encoding="utf-8-sig")
            parsed = json.loads(raw_text)
        except OSError:
            raise
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(
                f"Refusing to overwrite unreadable or malformed config {config_path}: {exc}"
            ) from exc
        if not isinstance(parsed, dict):
            raise ValueError(
                f"Refusing to overwrite non-object config {config_path}: "
                f"expected JSON object, got {type(parsed).__name__}"
            )
        data = parsed

    peer_rev = data.setdefault("peer_reviewers", {})
    if not isinstance(peer_rev, dict):
        peer_rev = {}
        data["peer_reviewers"] = peer_rev

    prov_cfg = peer_rev.setdefault(provider_key, {})
    if not isinstance(prov_cfg, dict):
        prov_cfg = {}
        peer_rev[provider_key] = prov_cfg

    prov_cfg["enabled"] = bool(enabled)
    if model and model.strip():
        prov_cfg["default_model"] = model.strip()
    elif enabled and not str(prov_cfg.get("default_model") or "").strip():
        inherited_model = _resolve_ssot_default_model(provider_key, cwd=eff_cwd)
        if inherited_model:
            prov_cfg["default_model"] = inherited_model
    if effort and effort.strip():
        prov_cfg["effort"] = effort.strip()

    config_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        from fractalpus.bus_io import atomic_write_json

        atomic_write_json(config_path, data, indent=2)
    except ImportError:
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(config_path.parent),
                prefix=f".{config_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                tmp.write(json.dumps(data, indent=2) + "\n")
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, config_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    det = detect_peer_reviewers(eff_cwd)
    det["ok"] = True
    det["provider"] = norm
    det["provider_key"] = provider_key
    det["enabled"] = bool(enabled)
    return det


def _collect_git_diff(
    cwd: Path,
    *,
    base: str | None = None,
) -> tuple[list[str], str]:
    """Collect changed files and unified diff from git safely with empty fallback."""
    if not (cwd / ".git").exists():
        return [], ""

    def _run_git(git_args: list[str]) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(
                ["git", *git_args],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None

    if base:
        names_res = _run_git(["diff", "--name-only", f"{base}...HEAD"])
        diff_res = _run_git(["diff", f"{base}...HEAD"])
    else:
        names_res = _run_git(["diff", "--name-only", "HEAD"])
        diff_res = _run_git(["diff", "HEAD"])
        if names_res is None or names_res.returncode != 0:
            names_res = _run_git(["diff", "--name-only"])
            diff_res = _run_git(["diff"])

    files = [
        line.strip()
        for line in ((names_res.stdout if names_res and names_res.returncode == 0 else "") or "").splitlines()
        if line.strip() and not _is_excluded_diff_path(line.strip())
    ]
    diff_text = _filter_diff_text((diff_res.stdout if diff_res and diff_res.returncode == 0 else "") or "")

    if not base:
        untracked_res = _run_git(["ls-files", "--others", "--exclude-standard"])
        if untracked_res is not None and untracked_res.returncode == 0 and untracked_res.stdout:
            seen = set(files)
            for line in untracked_res.stdout.splitlines():
                item = line.strip()
                if item and item not in seen and not _is_excluded_diff_path(item):
                    files.append(item)
                    seen.add(item)

    if not base and not files:
        for ref in ("origin/main", "main"):
            fb_names = _run_git(["diff", "--name-only", f"{ref}...HEAD"])
            if fb_names is not None and fb_names.returncode == 0 and fb_names.stdout.strip():
                fb_diff = _run_git(["diff", f"{ref}...HEAD"])
                files = [
                    line.strip()
                    for line in fb_names.stdout.splitlines()
                    if line.strip() and not _is_excluded_diff_path(line.strip())
                ]
                diff_text = _filter_diff_text((fb_diff.stdout if fb_diff and fb_diff.returncode == 0 else "") or "")
                break

    return files, diff_text


def _count_prior_passes(ledger_path: Path, *, pr: str | None, diff_hash: str | None) -> int:
    """Count prior completed passes for target pr or diff_hash in ledger."""
    if not ledger_path.is_file():
        return 0
    count = 0
    try:
        with open(ledger_path, "r", encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except Exception:
                    continue
                if not isinstance(record, dict):
                    continue
                # Only count successful or completed passes
                if record.get("exit_code") != 0 and record.get("status") not in ("success", "completed", "ok"):
                    continue
                matched = False
                if pr and str(record.get("pr")) == str(pr):
                    matched = True
                elif diff_hash and str(record.get("diff_hash")) == str(diff_hash):
                    matched = True
                if matched:
                    count += 1
    except OSError:
        return 0
    return count


def _latest_prior_pass_record(
    ledger_path: Path, *, pr: str | None, diff_hash: str | None
) -> dict[str, Any] | None:
    """Return the most recent completed pass record matching pr or diff_hash."""
    if not ledger_path.is_file():
        return None
    latest: dict[str, Any] | None = None
    try:
        with open(ledger_path, "r", encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except Exception:
                    continue
                if not isinstance(record, dict):
                    continue
                if record.get("exit_code") != 0 and record.get("status") not in ("success", "completed", "ok"):
                    continue
                matched = False
                if pr and str(record.get("pr")) == str(pr):
                    matched = True
                elif diff_hash and str(record.get("diff_hash")) == str(diff_hash):
                    matched = True
                if matched:
                    latest = record
    except OSError:
        return None
    return latest


def _is_clean_lgtm(output_text: str | None) -> bool:
    """Return True when review output indicates a clean LGTM with no blocking findings."""
    if not output_text or not isinstance(output_text, str):
        return False
    low = output_text.lower()
    if any(tok in low for tok in ("[p0]", "[p1]", "verdict: fail", "verdict:fail", "block merge")):
        return False
    return any(
        tok in low
        for tok in ("verdict: pass", "verdict:pass", "lgtm", "no blocking findings", "no issues found")
    )


def _append_ledger(ledger_path: Path, record: dict[str, Any]) -> None:
    """Safely append a completed pass record to .ops/peer_review_ledger.jsonl."""
    try:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with open(ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        pass


def _maybe_ingest_astra_scars(
    output_text: str | None,
    *,
    chosen_provider: str,
    repo_root: Path,
) -> dict[str, Any] | None:
    """Best-effort ingestion of Astra [P0]/[P1]/[P2] findings into the scar ledger."""
    if not output_text or not isinstance(output_text, str):
        return None
    if chosen_provider != "codex" and not any(
        tag in output_text for tag in ("[P0]", "[P1]", "[P2]")
    ):
        return None
    try:
        from fractalpus.quality.astra_scar_ingestor import (
            extract_astra_findings_from_markdown,
            ingest_astra_scars,
        )

        findings = extract_astra_findings_from_markdown(
            output_text, source=chosen_provider
        )
        if not findings:
            return None
        scar_report = ingest_astra_scars(
            findings, strict=False, repo_root=repo_root
        )
        return {
            "accepted_count": len(scar_report.accepted),
            "verified_count": scar_report.verified_count,
            "unverified_count": scar_report.unverified_count,
            "deduplicated_count": scar_report.deduplicated_count,
            "rejected_count": len(scar_report.rejected),
            "verified_scar_ids": [
                r.scar_id for r in scar_report.accepted if r.receipt_verified
            ],
        }
    except Exception:
        return None


def run_peer_review(
    cwd: Path,
    *,
    provider: str = "auto",
    model: str | None = None,
    effort: str = "auto",
    scope: str = "pr",
    prompt: str | None = None,
    pr: str | None = None,
    base: str | None = None,
    diff_files: Sequence[str] | None = None,
    diff_hash: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    timeout: int = 300,
) -> dict[str, Any]:
    """Execute peer review against target scope with anti-slop caps and graceful fallback.

    Guarantees:
      - Graceful Degradation: If no enabled+available provider is found, returns
        status='unavailable_fallback_same_harness', exit_code=0, skipped=True.
      - Blast-Radius / Doc-Only Gating: If not force, doc-only diffs are skipped with
        status='skipped_trivial_diff'; high-blast-radius and non-doc diffs run Pass-1
        review regardless of file count.
      - Anti-Slop Hard Cap: Enforces max_passes_per_pr = 1 via .ops/peer_review_ledger.jsonl.
      - Dispatches to invoke_claude_portable (for claude-code) or invoke_astra_portable (for codex).
      - Appends record to .ops/peer_review_ledger.jsonl on successful non-dry-run completion.
    """
    eff_cwd = Path(cwd).resolve()
    det = detect_peer_reviewers(eff_cwd)
    max_passes = int(det.get("max_passes_per_pr", 1))

    norm_provider = normalize_provider(provider)
    chosen_provider: str | None = None

    if norm_provider == "auto":
        if det.get("preferred_provider"):
            chosen_provider = det["preferred_provider"]
        elif force:
            if det["providers"]["claude_code"]["available"]:
                chosen_provider = "claude-code"
            elif det["providers"]["codex"]["available"]:
                chosen_provider = "codex"
    else:
        chosen_provider = norm_provider

    # 1. Graceful Degradation: No provider found
    if chosen_provider is None:
        return {
            "ok": True,
            "status": "unavailable_fallback_same_harness",
            "exit_code": 0,
            "skipped": True,
            "reason": "No enabled and available peer reviewer provider found.",
            "provider": None,
            "dry_run": dry_run,
        }

    provider_key = "claude_code" if chosen_provider == "claude-code" else "codex"
    prov_info = det["providers"].get(provider_key, {})

    # Check enabled state unless forced
    if not force and not prov_info.get("enabled"):
        return {
            "ok": True,
            "status": "unavailable_fallback_same_harness",
            "exit_code": 0,
            "skipped": True,
            "reason": f"Provider '{chosen_provider}' is not enabled in configuration.",
            "provider": chosen_provider,
            "dry_run": dry_run,
        }

    # Check availability (CLI present or discoverable) unless dry_run
    if not dry_run and not prov_info.get("available"):
        return {
            "ok": True,
            "status": "unavailable_fallback_same_harness",
            "exit_code": 0,
            "skipped": True,
            "reason": f"Provider '{chosen_provider}' CLI executable is not available on PATH.",
            "provider": chosen_provider,
            "dry_run": dry_run,
        }

    # 2. Collect diff and files
    files: list[str] = list(diff_files) if diff_files is not None else []
    diff_text = ""
    if diff_files is None:
        files, diff_text = _collect_git_diff(eff_cwd, base=base)

    eff_diff_hash = diff_hash
    if eff_diff_hash is None:
        if diff_text:
            eff_diff_hash = hashlib.sha256(diff_text.encode("utf-8")).hexdigest()[:16]
        elif files:
            eff_diff_hash = hashlib.sha256(" ".join(sorted(files)).encode("utf-8")).hexdigest()[:16]
        else:
            eff_diff_hash = "empty_diff"

    # 3. Blast-Radius / Doc-Only Gating
    blast_radius = classify_diff_blast_radius(files)
    is_doc_only = blast_radius["is_doc_only"]
    is_high_blast_radius = blast_radius["is_high_blast_radius"]

    if not force:
        if is_high_blast_radius:
            pass
        elif is_doc_only:
            return {
                "ok": True,
                "status": "skipped_trivial_diff",
                "skipped": True,
                "exit_code": 0,
                "reason": "Diff contains only documentation files (.md, .txt, .rst)",
                "files": files,
                "diff_hash": eff_diff_hash,
                "blast_radius": blast_radius,
                "provider": chosen_provider,
                "dry_run": dry_run,
            }

    # 4. Anti-Slop Hard Cap & Clean Pass-1 LGTM Early Exit
    ledger_path = eff_cwd / ".ops" / "peer_review_ledger.jsonl"
    prior_passes = _count_prior_passes(ledger_path, pr=pr, diff_hash=eff_diff_hash)
    if not force and prior_passes >= max_passes:
        return {
            "ok": True,
            "status": "skipped_max_passes_reached",
            "skipped": True,
            "exit_code": 0,
            "reason": f"Max peer review passes ({max_passes}) already reached for target (found {prior_passes}).",
            "passes_recorded": prior_passes,
            "max_passes_per_pr": max_passes,
            "pr": pr,
            "diff_hash": eff_diff_hash,
            "provider": chosen_provider,
            "dry_run": dry_run,
        }
    if not force and prior_passes >= 1 and max_passes >= 2:
        latest_pass = _latest_prior_pass_record(ledger_path, pr=pr, diff_hash=eff_diff_hash)
        if isinstance(latest_pass, dict) and (
            bool(latest_pass.get("clean_lgtm"))
            or str(latest_pass.get("verdict") or "").upper() == "LGTM"
        ):
            return {
                "ok": True,
                "status": "skipped_clean_lgtm",
                "skipped": True,
                "exit_code": 0,
                "reason": "Prior pass returned clean LGTM; skipping unnecessary follow-up pass.",
                "passes_recorded": prior_passes,
                "max_passes_per_pr": max_passes,
                "pr": pr,
                "diff_hash": eff_diff_hash,
                "provider": chosen_provider,
                "dry_run": dry_run,
            }

    # 5. Resolve model, effort, and review prompt
    if chosen_provider == "claude-code":
        eff_model = model if model is not None else prov_info.get("default_model")
    else:
        eff_model = model or prov_info.get("default_model") or _resolve_ssot_default_model(provider_key)
    eff_effort = effort or prov_info.get("effort") or "auto"

    if prompt and prompt.strip():
        eff_prompt = prompt.strip()
    else:
        target_desc = f"PR #{pr}" if pr else f"scope '{scope}'"
        base_desc = f" against base '{base}'" if base else ""
        eff_prompt = (
            f"Perform an independent second-opinion cross-family peer review of {target_desc}{base_desc}. "
            "Focus strictly on high-leverage architectural correctness, edge cases, state transitions, "
            "security/concurrency hazards, error handling, contract adherence, and test coverage. "
            "Cite exact file:line evidence for any identified defects. Do not generate nitpick or cosmetic style comments."
        )

    # 6. Dry Run Check
    if dry_run:
        return {
            "ok": True,
            "status": "dry_run",
            "exit_code": 0,
            "skipped": False,
            "dry_run": True,
            "provider": chosen_provider,
            "model": eff_model,
            "effort": eff_effort,
            "prompt": eff_prompt,
            "files": files,
            "diff_hash": eff_diff_hash,
            "summary": f"[DRY RUN] Peer review via {chosen_provider} ({eff_model}, effort={eff_effort}) for {len(files)} file(s).",
        }

    # 7. Dispatch
    t0 = time.monotonic()
    exit_code = 1
    output_text: str | None = None
    summary_text: str | None = None
    error_msg: str | None = None
    dispatcher_skipped = False
    dispatcher_status: str | None = None
    dispatcher_reason: str | None = None
    token_telemetry: dict[str, Any] = {
        "input_tokens": None,
        "cached_input_tokens": None,
        "cache_read_input_tokens": None,
        "output_tokens": None,
        "reasoning_tokens": None,
        "total_cost_usd": None,
        "session_id": None,
        "duration_ms": None,
        "token_source": None,
    }

    if chosen_provider == "claude-code":
        claude_mod = _get_claude_portable()
        if claude_mod is None or not hasattr(claude_mod, "run_claude"):
            return {
                "ok": False,
                "status": "error",
                "exit_code": 1,
                "skipped": False,
                "error": "invoke_claude_portable dispatcher is not available",
                "provider": chosen_provider,
                "dry_run": False,
            }

        try:
            receipt = claude_mod.run_claude(
                prompt=eff_prompt,
                cwd=eff_cwd,
                model=eff_model,
                effort=eff_effort,
                mode="review",
                timeout=timeout,
                dry_run=False,
                policy_root=eff_cwd,
            )
            exit_code = receipt.exit_code
            output_text = receipt.result_text
            summary_text = receipt.result_text
            error_msg = receipt.error
            if bool(getattr(receipt, "skipped", False)):
                dispatcher_skipped = True
                dispatcher_status = str(getattr(receipt, "status", None) or "skipped")
                dispatcher_reason = getattr(receipt, "reason", None)
            if getattr(receipt, "input_tokens", None) is not None:
                token_telemetry["input_tokens"] = receipt.input_tokens
                token_telemetry["token_source"] = "claude_json"
            if getattr(receipt, "cache_read_input_tokens", None) is not None:
                token_telemetry["cache_read_input_tokens"] = receipt.cache_read_input_tokens
                token_telemetry["cached_input_tokens"] = receipt.cache_read_input_tokens
            if getattr(receipt, "output_tokens", None) is not None:
                token_telemetry["output_tokens"] = receipt.output_tokens
                token_telemetry["token_source"] = "claude_json"
            if getattr(receipt, "total_cost_usd", None) is not None:
                token_telemetry["total_cost_usd"] = receipt.total_cost_usd
            if getattr(receipt, "session_id", None) is not None:
                token_telemetry["session_id"] = receipt.session_id
            if getattr(receipt, "duration_ms", None) is not None:
                token_telemetry["duration_ms"] = receipt.duration_ms
        except Exception as exc:
            exit_code = 1
            error_msg = f"Failed to dispatch Claude review: {exc}"

    elif chosen_provider == "codex":
        astra_mod = _get_astra_portable()
        if astra_mod is None or not hasattr(astra_mod, "main"):
            return {
                "ok": False,
                "status": "error",
                "exit_code": 1,
                "skipped": False,
                "error": "invoke_astra_portable dispatcher is not available",
                "provider": chosen_provider,
                "dry_run": False,
            }

        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "review_output.md"
            meta_file = Path(td) / "review_meta.json"
            argv = [
                "--cwd", str(eff_cwd),
                "--model", eff_model,
                "--effort", eff_effort,
                "--pass-index", str(prior_passes + 1),
                "--prompt", eff_prompt,
                "--timeout", str(timeout),
                "-o", str(out_file),
                "--meta-json", str(meta_file),
            ]
            if base:
                argv.extend(["--base", base])

            try:
                exit_code = astra_mod.main(argv)
                if out_file.is_file():
                    output_text = out_file.read_text(encoding="utf-8-sig")
                    summary_text = output_text
                if meta_file.is_file():
                    try:
                        meta = json.loads(meta_file.read_text(encoding="utf-8-sig"))
                        if isinstance(meta, dict):
                            if meta.get("error"):
                                error_msg = str(meta["error"])
                            if bool(meta.get("skipped")):
                                dispatcher_skipped = True
                                dispatcher_status = str(meta.get("status") or "skipped")
                                dispatcher_reason = meta.get("reason")
                            for tok_key in (
                                "input_tokens",
                                "cached_input_tokens",
                                "output_tokens",
                                "reasoning_tokens",
                                "token_source",
                            ):
                                if meta.get(tok_key) is not None:
                                    token_telemetry[tok_key] = meta.get(tok_key)
                    except Exception:
                        pass
            except Exception as exc:
                exit_code = 1
                error_msg = f"Failed to dispatch Codex review: {exc}"
    else:
        return {
            "ok": False,
            "status": "error",
            "exit_code": 1,
            "skipped": False,
            "error": f"Unsupported provider: {chosen_provider}",
            "provider": chosen_provider,
        }

    elapsed_s = round(time.monotonic() - t0, 3)

    # 8. Record completed pass in ledger on success (never for skipped dispatches)
    if exit_code == 0 and dispatcher_skipped:
        skipped_result: dict[str, Any] = {
            "ok": True,
            "status": dispatcher_status or "skipped",
            "exit_code": 0,
            "skipped": True,
            "provider": chosen_provider,
            "model": eff_model,
            "effort": eff_effort,
            "elapsed_s": elapsed_s,
            "summary": summary_text,
            "output": output_text,
            "error": error_msg,
            "pr": pr,
            "diff_hash": eff_diff_hash,
            "files": files,
            "dry_run": False,
        }
        if dispatcher_reason is not None:
            skipped_result["reason"] = dispatcher_reason
        return skipped_result

    astra_scars: dict[str, Any] | None = None
    clean_lgtm = _is_clean_lgtm(output_text) if exit_code == 0 else False
    verdict = ("LGTM" if clean_lgtm else "FINDINGS") if exit_code == 0 else "ERROR"
    if exit_code == 0 and token_telemetry.get("token_source") is None:
        in_chars = len(eff_prompt)
        out_chars = len(output_text or "")
        if in_chars > 0 or out_chars > 0:
            token_telemetry = {
                "input_tokens": max(1, (in_chars + 3) // 4) if in_chars > 0 else 0,
                "cached_input_tokens": 0,
                "output_tokens": max(1, (out_chars + 3) // 4) if out_chars > 0 else 0,
                "reasoning_tokens": 0,
                "token_source": "estimated_from_chars",
            }
    if exit_code == 0:
        astra_scars = _maybe_ingest_astra_scars(
            output_text,
            chosen_provider=chosen_provider,
            repo_root=eff_cwd,
        )
        ledger_record: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "provider": chosen_provider,
            "model": eff_model,
            "effort": eff_effort,
            "pr": pr,
            "diff_hash": eff_diff_hash,
            "scope": scope,
            "pass_index": prior_passes + 1,
            "max_passes_per_pr": max_passes,
            "clean_lgtm": clean_lgtm,
            "verdict": verdict,
            "files_count": len(files),
            "files": files,
            "exit_code": 0,
            "status": "success",
            "elapsed_s": elapsed_s,
            "input_tokens": token_telemetry.get("input_tokens"),
            "cached_input_tokens": token_telemetry.get("cached_input_tokens"),
            "cache_read_input_tokens": token_telemetry.get("cache_read_input_tokens"),
            "output_tokens": token_telemetry.get("output_tokens"),
            "reasoning_tokens": token_telemetry.get("reasoning_tokens"),
            "total_cost_usd": token_telemetry.get("total_cost_usd"),
            "session_id": token_telemetry.get("session_id"),
            "duration_ms": token_telemetry.get("duration_ms"),
            "token_source": token_telemetry.get("token_source"),
        }
        if astra_scars and (
            astra_scars["accepted_count"] > 0 or astra_scars["rejected_count"] > 0
        ):
            ledger_record["astra_scars"] = astra_scars
        _append_ledger(ledger_path, ledger_record)

    result_payload: dict[str, Any] = {
        "ok": exit_code == 0,
        "status": "success" if exit_code == 0 else "failed",
        "exit_code": exit_code,
        "skipped": False,
        "provider": chosen_provider,
        "model": eff_model,
        "effort": eff_effort,
        "pass_index": prior_passes + 1,
        "max_passes_per_pr": max_passes,
        "clean_lgtm": clean_lgtm,
        "verdict": verdict,
        "elapsed_s": elapsed_s,
        "summary": summary_text,
        "output": output_text,
        "error": error_msg,
        "pr": pr,
        "diff_hash": eff_diff_hash,
        "files": files,
        "dry_run": False,
        "input_tokens": token_telemetry.get("input_tokens"),
        "cached_input_tokens": token_telemetry.get("cached_input_tokens"),
        "cache_read_input_tokens": token_telemetry.get("cache_read_input_tokens"),
        "output_tokens": token_telemetry.get("output_tokens"),
        "reasoning_tokens": token_telemetry.get("reasoning_tokens"),
        "total_cost_usd": token_telemetry.get("total_cost_usd"),
        "session_id": token_telemetry.get("session_id"),
        "duration_ms": token_telemetry.get("duration_ms"),
        "token_source": token_telemetry.get("token_source"),
    }
    if astra_scars is not None:
        result_payload["astra_scars"] = astra_scars
    return result_payload


def main(argv_in: Sequence[str] | None = None) -> int:
    """CLI entrypoint for scripts.peer_reviewer."""
    parser = argparse.ArgumentParser(description="Unified Peer Reviewer Abstraction")
    parser.add_argument("--status", action="store_true", help="Display peer reviewer detection status.")
    parser.add_argument("--provider", default="auto", choices=VALID_PROVIDER_INPUTS, help="Target peer review provider.")
    parser.add_argument("--model", default=None, help="Override default expert model.")
    parser.add_argument("--effort", default="auto", help="Reasoning effort level (e.g. low, medium, high, auto).")
    parser.add_argument("--scope", default="pr", help="Review scope (e.g. pr, architecture, commit).")
    parser.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview invocation without executing.")
    parser.add_argument("--json", action="store_true", help="Output result as JSON.")
    parser.add_argument("--force", action="store_true", help="Bypass enabled check and anti-slop skip caps.")
    parser.add_argument("--pr", default=None, help="PR identifier/number for ledger tracking.")
    parser.add_argument("--base", default=None, help="Base branch/ref for diff computation.")
    parser.add_argument("--prompt", default=None, help="Custom peer review instruction prompt.")
    parser.add_argument("--cwd", type=Path, default=None, help="Target working directory.")

    args = parser.parse_args(argv_in)
    cwd = (args.cwd or Path.cwd()).resolve()

    if args.status:
        result = detect_peer_reviewers(cwd=cwd)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Peer Reviewers Status ({cwd}):")
            providers = result.get("providers") or {}
            for name, info in providers.items():
                if isinstance(info, dict):
                    print(
                        f"  {name:12s} enabled={bool(info.get('enabled'))} "
                        f"available={bool(info.get('available'))} "
                        f"model={info.get('default_model')} "
                        f"effort={info.get('effort')}"
                    )
            print(f"Preferred Provider : {result.get('preferred_provider')}")
            print(f"Invoke Hint        : {result.get('invoke_hint')}")
        return 0

    res = run_peer_review(
        cwd=cwd,
        provider=args.provider,
        model=args.model,
        effort=args.effort,
        scope=args.scope,
        prompt=args.prompt,
        pr=args.pr,
        base=args.base,
        force=bool(args.force),
        dry_run=bool(args.dry_run),
    )

    if args.json:
        print(json.dumps(res, indent=2))
    else:
        if res.get("skipped"):
            print(f"Peer review skipped: {res.get('reason')} (status: {res.get('status')})")
        elif res.get("ok"):
            print(f"Peer review succeeded ({res.get('provider')}) in {res.get('elapsed_s')}s.")
            if res.get("summary"):
                print("\n" + str(res["summary"]))
        else:
            print(f"Peer review failed ({res.get('provider')}): {res.get('error')}", file=sys.stderr)

    return res.get("exit_code", 0) if res.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
