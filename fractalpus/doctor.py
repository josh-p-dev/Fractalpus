"""Fractalpus v3 unified read-only health diagnostic & safe repair engine.

Pure Python 3.10+ stdlib only (``python -I`` safe, zero external dependencies,
zero network calls by default). Strictly read-only unless ``--fix`` is passed
without ``--dry-run``.
"""

from __future__ import annotations

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import site
import subprocess
import sys
import tempfile
import time
from typing import Any

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:  # pragma: no cover - direct-script / python -I -S fallback
    import importlib.util as _importlib_util

    _subproc_utils_path = Path(__file__).resolve().parent / "subprocess_utils.py"
    _loaded_silent_kwargs: Any = None
    if _subproc_utils_path.is_file():
        _subproc_spec = _importlib_util.spec_from_file_location(
            "_fractalpus_subprocess_utils_standalone", _subproc_utils_path
        )
        if _subproc_spec is not None and _subproc_spec.loader is not None:
            _subproc_mod = _importlib_util.module_from_spec(_subproc_spec)
            _subproc_spec.loader.exec_module(_subproc_mod)
            _loaded_silent_kwargs = getattr(
                _subproc_mod, "windows_silent_subprocess_kwargs", None
            )

    def windows_silent_subprocess_kwargs(
        creationflags: int = 0,
        *,
        platform: str | None = None,
    ) -> dict[str, Any]:
        if callable(_loaded_silent_kwargs):
            return _loaded_silent_kwargs(creationflags, platform=platform)
        target_platform = platform if platform is not None else sys.platform
        if target_platform == "win32":
            detached = int(getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
            new_console = int(getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010))
            no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
            flags = (int(creationflags) & ~(detached | new_console)) | no_window
            kwargs: dict[str, Any] = {"creationflags": flags}
            if hasattr(subprocess, "STARTUPINFO"):
                si = subprocess.STARTUPINFO()
                si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
                si.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
                kwargs["startupinfo"] = si
            return kwargs
        return {"creationflags": int(creationflags)} if creationflags else {}

SCHEMA_VERSION = "1.0"
COMMAND_NAME = "fractalpus doctor"
DEFAULT_UPGRADE_LOCK_NAME = "fractalpus-upgrade.lock"
DEFAULT_STALE_TTL_SECONDS = 600.0
DEFAULT_WORKTREE_ALERT_THRESHOLD = 20

CHECK_IDS: tuple[str, ...] = (
    "lock.upgrade_stale",
    "lock.pip_debris",
    "lease.ops_expired",
    "lease.heterarchy_audit",
    "parity.release_semver",
    "parity.live_runtime_plugin",
    "parity.plugin_root_order",
    "parity.ops_lock_json",
    "parity.split_brain",
    "plugin.legacy_conflicts",
    "hooks.registration",
    "hooks.hash_runtime",
    "shifts.orphaned_cards",
    "worktree.stale_merged",
    "train.hygiene",
    "config.schema_valid",
    "config.banned_models",
    "config.local_gitignored",
    "env.path_shim_shadow",
    "ops.state_files",
    "smartscripts.integrity",
    "prereq.toolchains",
    "organ.runtime_activation",
)

_DEBRIS_RE = re.compile(r"^(?:~+ractalpus-.*\.dist-info|~-fractalpus-.*)$", re.IGNORECASE)
_PYPROJECT_VER_RE = re.compile(r'(?m)^\s*version\s*=\s*["\']([^"\']+)["\']')
_PYPROJECT_NAME_RE = re.compile(r'(?m)^\s*name\s*=\s*["\']([^"\']+)["\']')
_HOOK_SCRIPT_RE = re.compile(r"hooks[\\/]+([A-Za-z0-9_.-]+\.py)")
# Intentionally unregistered in hooks.json because hooks/post_tool_use.py invokes them directly (AG-W1 / NC-W1).
_DELEGATED_HOOK_SCRIPTS: frozenset[str] = frozenset({"tool_output_spooled_filter.py"})
_DEFAULT_BANNED_MODELS = (
    "flash_lite",
    "flash-lite",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "hydrogen",
    "neon-xhigh",
)
_DEFAULT_UNIVERSAL_BANNED_MODELS: tuple[str, ...] = tuple(
    s for s in _DEFAULT_BANNED_MODELS if s != "neon-xhigh"
)
_DEFAULT_CHILD_ONLY_BANNED_MODELS: tuple[str, ...] = ("carbon", "neon-xhigh")
_NON_MODEL_CONFIG_KEYS: frozenset[str] = frozenset(
    {"peer_sniper_effort", "peer_sniper_enabled", "aliases", "role_overrides"}
)
_KNOWN_CLI_MODEL_TIERS: frozenset[str] = frozenset(
    {"l0", "l1", "l2", "l3", "l3_subagent", "worker", "subagent", "peer_sniper"}
)
_DEFAULT_TIER_REPLACEMENTS: dict[str, str] = {
    "l0": "gemini-4-neon-high",
    "l1": "gemini-4-neon-high",
    "l2": "gemini-4-neon-high",
    "l3": "gemini-helium-high",
    "l3_subagent": "gemini-helium-high",
    "worker": "gemini-helium-high",
    "subagent": "gemini-helium-high",
    "peer_sniper": "gpt-6.3-astra",
}
_FALLBACK_ALLOWED_MODELS: tuple[str, ...] = (
    "gemini-4-neon-high",
    "gemini-helium-high",
    "gemini-helium-medium",
    "gemini-helium-low",
    "gpt-6.3-astra",
)
_LOCAL_CONFIG_GITIGNORE_PATTERNS: frozenset[str] = frozenset(
    {
        ".ops/",
        "/.ops/",
        ".ops",
        "/.ops",
        ".ops/*",
        "/.ops/*",
        ".ops/**",
        "/.ops/**",
        ".ops/fractalpus.local.json",
        "/.ops/fractalpus.local.json",
        "fractalpus.local.json",
        "*.local.json",
        "**/*.local.json",
    }
)
_OPS_GITIGNORE_PATTERNS: frozenset[str] = frozenset(
    {
        ".ops/",
        "/.ops/",
        ".ops",
        "/.ops",
        ".ops/*",
        "/.ops/*",
        ".ops/**",
        "/.ops/**",
    }
)
_CAPTURE_GITIGNORE_PATTERNS: frozenset[str] = frozenset(
    {
        ".ops/captures/",
        "/.ops/captures/",
        ".ops/captures",
        "/.ops/captures",
        ".ops/captures/*",
        "/.ops/captures/*",
        ".ops/captures/**",
        "/.ops/captures/**",
        "*.cul-capture.png",
        "*.cul-capture.mp4",
        "*.cul-capture.*",
        "cul-capture.*",
    }
)
_TOPOLOGY_PARALLELISM_KEYS: tuple[tuple[str, str, str], ...] = (
    ("topology", "max_parallel_l1", "topology.max_parallel_l1"),
    ("topology", "max_parallel_l2_per_l1", "topology.max_parallel_l2_per_l1"),
    ("topology", "max_parallel_l3_per_l2", "topology.max_parallel_l3_per_l2"),
    ("topology", "max_subagents_per_l3", "topology.max_subagents_per_l3"),
    ("topology", "max_workers_per_l2", "topology.max_workers_per_l2"),
    ("planning", "default_max_l2_per_l1", "planning.default_max_l2_per_l1"),
)
_BROWSER_EXECUTABLES: tuple[str, ...] = (
    "chrome",
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "msedge",
    "microsoft-edge",
    "brave",
    "brave-browser",
)

_MISSION_TEMPLATE: dict[str, Any] = {
    "schema_version": "1.0",
    "mission": "Describe the active mission objective.",
    "status": "active",
    "updated_at": "",
}
_CURRENT_TEMPLATE = (
    "# Current Mission State\n\n"
    "- Status: active\n"
    "- Next action: update this file with the active shift summary.\n"
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: str) -> datetime | None:
    try:
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == 259
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


_RUN_CACHE: ContextVar[dict[str, Any] | None] = ContextVar("_fractalpus_doctor_run_cache", default=None)


def _resolve_ops_dir(repo_root: Path, *, filename: str | None = None) -> Path:
    """Resolve the effective ``.ops/`` directory (worktree-inheritance aware).

    Delegates to ``fractalpus.config_loader.resolve_ops_root`` (then
    ``scripts.config_loader.resolve_ops_root``), falling back to
    ``repo_root / ".ops"`` so ``python -I`` / isolated tests never crash.
    """
    cache = _RUN_CACHE.get()
    key = f"ops_dir:{repo_root}:{filename or ''}"
    if cache is not None and key in cache:
        return cache[key]
    result = repo_root / ".ops"
    for mod_name in ("fractalpus.config_loader", "scripts.config_loader"):
        try:
            mod = __import__(mod_name, fromlist=["resolve_ops_root"])
            resolver = getattr(mod, "resolve_ops_root", None)
            if callable(resolver):
                resolved = resolver(repo_root, filename=filename)
                if resolved is not None:
                    result = Path(resolved)
                    break
        except Exception:
            continue
    if cache is not None:
        cache[key] = result
    return result


def _resolve_primary_repo_root(repo_root: Path) -> Path | None:
    """Return the primary repo root when ``repo_root`` is a linked worktree."""
    cache = _RUN_CACHE.get()
    key = f"primary_root:{repo_root}"
    if cache is not None and key in cache:
        return cache[key]
    result: Path | None = None
    for mod_name in ("fractalpus.config_loader", "scripts.config_loader"):
        try:
            mod = __import__(mod_name, fromlist=["resolve_primary_repo_root"])
            resolver = getattr(mod, "resolve_primary_repo_root", None)
            if callable(resolver):
                primary = resolver(repo_root)
                result = Path(primary) if primary is not None else None
                break
        except Exception:
            continue
    if cache is not None:
        cache[key] = result
    return result


def _sha256_text_lf(path: Path) -> str:
    data = path.read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def _sha256_text_crlf(path: Path) -> str:
    data = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    return hashlib.sha256(data).hexdigest()


def _read_json(path: Path) -> tuple[Any | None, str | None]:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig")), None
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError) as exc:
        return None, str(exc)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _iter_config_layer_paths(repo_root: Path) -> list[tuple[str, Path]]:
    """Return layered config ``(label, path)`` pairs in precedence order, deduplicated."""
    candidates: list[tuple[str, Path]] = [
        ("fractalpus.config.json", repo_root / "fractalpus.config.json"),
    ]
    primary_root = _resolve_primary_repo_root(repo_root)
    for fname in ("fractalpus.json", "fractalpus.local.json"):
        rel = f".ops/{fname}"
        resolved_path = _resolve_ops_dir(repo_root, filename=fname) / fname
        if primary_root is not None:
            candidates.append((rel, primary_root / ".ops" / fname))
        candidates.append((rel, resolved_path))

    out: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for rel, path in candidates:
        try:
            canon = os.path.normcase(str(path.resolve()))
        except OSError:
            canon = os.path.normcase(str(path))
        if canon in seen:
            continue
        seen.add(canon)
        out.append((rel, path))
    return out


def _load_config_layers(repo_root: Path) -> list[tuple[str, Path, dict[str, Any]]]:
    """Load valid JSON object config layers in precedence order."""
    cache = _RUN_CACHE.get()
    key = f"config_layers:{repo_root}"
    if cache is not None and key in cache:
        return cache[key]
    layers: list[tuple[str, Path, dict[str, Any]]] = []
    for rel, path in _iter_config_layer_paths(repo_root):
        if not path.is_file():
            continue
        data, err = _read_json(path)
        if err or not isinstance(data, dict):
            continue
        layers.append((rel, path, data))
    if cache is not None:
        cache[key] = layers
    return layers


def audit_topology_parallelism(repo_root: Path | str) -> dict[str, Any]:
    """Audit layered topology/planning concurrency caps (read-only)."""
    root = Path(repo_root)
    limits: dict[str, int | None] = {dotted: None for _, _, dotted in _TOPOLOGY_PARALLELISM_KEYS}
    for _rel, _path, data in _load_config_layers(root):
        for section, field, dotted in _TOPOLOGY_PARALLELISM_KEYS:
            sec_data = data.get(section)
            if not isinstance(sec_data, dict) or field not in sec_data:
                continue
            val = sec_data[field]
            if val is None or (isinstance(val, int) and not isinstance(val, bool) and val == 0):
                limits[dotted] = None
            elif isinstance(val, int) and not isinstance(val, bool) and val > 0:
                limits[dotted] = val

    custom_limits = {k: v for k, v in limits.items() if v is not None}
    all_unlimited = not custom_limits
    summary = (
        "unlimited (recommended)"
        if all_unlimited
        else "custom_limits (" + ", ".join(f"{k}={v}" for k, v in custom_limits.items()) + ")"
    )
    return {
        "mode": "unlimited (recommended)" if all_unlimited else "custom_limits",
        "all_unlimited": all_unlimited,
        "recommended": True if all_unlimited else False,
        "limits": limits,
        "custom_limits": custom_limits,
        "summary": summary,
    }


def _find_ghost_hands_binary(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    bin_dirs: list[Path] = []
    try:
        home = Path.home()
    except RuntimeError:
        home = None
    if os.name == "nt":
        localappdata = os.environ.get("LOCALAPPDATA")
        if localappdata:
            bin_dirs.append(Path(localappdata) / "fractalpus" / "bin")
        if home is not None:
            bin_dirs.extend(
                [
                    home / "AppData" / "Local" / "fractalpus" / "bin",
                    home / ".local" / "bin",
                    home / ".fractalpus" / "bin",
                ]
            )
        filenames = (f"{name}.exe", name)
    else:
        if home is not None:
            bin_dirs.extend([home / ".local" / "bin", home / ".fractalpus" / "bin"])
        filenames = (name,)

    for d in bin_dirs:
        for fname in filenames:
            cand = d / fname
            try:
                if cand.is_file():
                    return str(cand)
            except OSError:
                continue
    return None


def _probe_browser_cdp() -> dict[str, Any]:
    executable: str | None = None
    for name in _BROWSER_EXECUTABLES:
        found = shutil.which(name)
        if found:
            executable = found
            break

    if executable is None:
        candidates: list[Path] = []
        if os.name == "nt":
            rel_paths = (
                Path("Google") / "Chrome" / "Application" / "chrome.exe",
                Path("Microsoft") / "Edge" / "Application" / "msedge.exe",
                Path("Chromium") / "Application" / "chrome.exe",
                Path("BraveSoftware") / "Brave-Browser" / "Application" / "brave.exe",
            )
            for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
                base = os.environ.get(env_key)
                if not base:
                    continue
                base_path = Path(base)
                for rel in rel_paths:
                    candidates.append(base_path / rel)
        elif sys.platform == "darwin":
            candidates.extend(
                [
                    Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                    Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
                    Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
                    Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
                ]
            )
        else:
            candidates.extend(
                [
                    Path("/usr/bin/google-chrome"),
                    Path("/usr/bin/google-chrome-stable"),
                    Path("/usr/bin/chromium"),
                    Path("/usr/bin/chromium-browser"),
                    Path("/usr/bin/microsoft-edge"),
                    Path("/usr/bin/brave-browser"),
                ]
            )
        for cand in candidates:
            try:
                if cand.is_file():
                    executable = str(cand)
                    break
            except OSError:
                continue

    cdp_url = os.environ.get("FRACTALPUS_CDP_URL") or os.environ.get("CDP_URL") or None
    return {
        "available": bool(executable or cdp_url),
        "executable": executable,
        "cdp_url": cdp_url,
    }


def _audit_hard_privacy_gitignore(repo_root: Path) -> dict[str, Any]:
    """Check whether ``.ops/`` or capture artifacts are covered by ``.gitignore``."""
    root = Path(repo_root)
    primary_root = _resolve_primary_repo_root(root)
    gi_candidates: list[Path] = []
    if primary_root is not None:
        gi_candidates.append(primary_root / ".gitignore")
    gi_candidates.append(root / ".gitignore")

    seen: set[str] = set()
    ops_ignored = False
    captures_matched = False
    matched_ops: set[str] = set()
    matched_captures: set[str] = set()
    gitignore_paths: list[str] = []

    for gi in gi_candidates:
        try:
            canon = os.path.normcase(str(gi.resolve()))
        except OSError:
            canon = os.path.normcase(str(gi))
        if canon in seen:
            continue
        seen.add(canon)
        if not gi.is_file():
            continue
        gitignore_paths.append(str(gi))
        try:
            lines = gi.read_text(encoding="utf-8-sig").splitlines()
        except OSError:
            continue
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("!"):
                neg = line[1:].strip()
                if neg in _OPS_GITIGNORE_PATTERNS:
                    ops_ignored = False
                    matched_ops.discard(neg)
                if neg in _CAPTURE_GITIGNORE_PATTERNS:
                    captures_matched = False
                    matched_captures.discard(neg)
                continue
            if line in _OPS_GITIGNORE_PATTERNS:
                ops_ignored = True
                matched_ops.add(line)
            if line in _CAPTURE_GITIGNORE_PATTERNS:
                captures_matched = True
                matched_captures.add(line)

    captures_ignored = bool(captures_matched or ops_ignored)
    matched_patterns = sorted(
        (matched_ops if ops_ignored else set()) | (matched_captures if captures_matched else set())
    )
    return {
        "covered": bool(ops_ignored or captures_ignored),
        "ops_ignored": bool(ops_ignored),
        "captures_ignored": bool(captures_ignored),
        "matched_patterns": matched_patterns,
        "gitignore_paths": gitignore_paths,
    }


def audit_ghost_hands_readiness(repo_root: Path | str) -> dict[str, Any]:
    """Read-only, non-invasive Ghost Hands readiness audit (safe in headless CI)."""
    root = Path(repo_root)
    configured = False
    merged_gh: dict[str, Any] = {}
    for _rel, _path, data in _load_config_layers(root):
        gh = data.get("ghost_hands")
        if isinstance(gh, dict):
            configured = True
            merged_gh.update(gh)

    config_info = {
        "configured": configured,
        "enabled": bool(merged_gh.get("enabled", False)),
        "tier_a_autonomous": merged_gh.get("tier_a_autonomous"),
        "tier_b_require_human_confirm": merged_gh.get("tier_b_require_human_confirm"),
        "hard_privacy_rail": merged_gh.get("hard_privacy_rail"),
    }
    cul_cli_path = _find_ghost_hands_binary("cul_cli")
    culd_path = _find_ghost_hands_binary("culd")
    browser_cdp = _probe_browser_cdp()
    hard_privacy_gitignore = _audit_hard_privacy_gitignore(root)
    return {
        "config": config_info,
        "cul_cli_path": cul_cli_path,
        "culd_path": culd_path,
        "binaries_available": bool(cul_cli_path and culd_path),
        "browser_cdp": browser_cdp,
        "hard_privacy_gitignore": hard_privacy_gitignore,
        "headless_ci_safe": True,
        "ready": bool(config_info["enabled"] and hard_privacy_gitignore["covered"]),
    }


def normalize_crlf_receipts(repo_root: Path | str, *, dry_run: bool = True) -> dict[str, Any]:
    """Detect (and optionally normalize to LF) CRLF in canonical ``.ops/`` JSONL receipts."""
    root = Path(repo_root)
    ops_dir = _resolve_ops_dir(root)
    scanned_files: list[str] = []
    crlf_files: list[str] = []
    normalized_files: list[str] = []
    errors: dict[str, str] = {}

    if not ops_dir.is_dir():
        return {
            "ops_dir": str(ops_dir),
            "dry_run": bool(dry_run),
            "scanned_files": scanned_files,
            "crlf_files": crlf_files,
            "normalized_files": normalized_files,
            "errors": errors,
        }

    candidates: list[Path] = [
        ops_dir / "jev_receipts.jsonl",
        ops_dir / "cul_outcomes.jsonl",
        *sorted(ops_dir.glob("heterarchy*.jsonl")),
    ]
    leases_dir = ops_dir / "leases"
    if leases_dir.is_dir():
        candidates.extend(sorted(leases_dir.glob("*.jsonl")))

    unique_existing: list[Path] = []
    seen: set[str] = set()
    for p in candidates:
        if not p.is_file():
            continue
        try:
            canon = os.path.normcase(str(p.resolve()))
        except OSError:
            canon = os.path.normcase(str(p))
        if canon in seen:
            continue
        seen.add(canon)
        unique_existing.append(p)
    unique_existing.sort(key=lambda item: str(item))

    for path in unique_existing:
        spath = str(path)
        scanned_files.append(spath)
        try:
            raw = path.read_bytes()
        except OSError as exc:
            errors[spath] = str(exc)
            continue
        if b"\r\n" not in raw:
            continue
        crlf_files.append(spath)
        if dry_run:
            continue
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tf:
                tmp_path = tf.name
                tf.write(raw.replace(b"\r\n", b"\n"))
            os.replace(tmp_path, path)
            tmp_path = None
            normalized_files.append(spath)
        except OSError as exc:
            errors[spath] = str(exc)
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    return {
        "ops_dir": str(ops_dir),
        "dry_run": bool(dry_run),
        "scanned_files": scanned_files,
        "crlf_files": crlf_files,
        "normalized_files": normalized_files,
        "errors": errors,
    }


def _make_check(
    check_id: str,
    *,
    severity: str = "INFO",
    status: str = "ok",
    fixable: bool = False,
    fixed: bool = False,
    destructive: bool = False,
    symptom: str = "",
    root_cause: str = "",
    evidence: dict[str, Any] | None = None,
    remediation: str = "",
    duration_ms: float = 0.0,
) -> dict[str, Any]:
    return {
        "id": check_id,
        "severity": severity,
        "status": status,
        "fixable": bool(fixable),
        "fixed": bool(fixed),
        "destructive": bool(destructive),
        "symptom": symptom,
        "root_cause": root_cause,
        "evidence": evidence if evidence is not None else {},
        "remediation": remediation,
        "duration_ms": round(max(0.0, duration_ms), 3),
    }


def _site_packages_dirs(plugins_dir: Path | None) -> list[Path]:
    dirs: list[Path] = []
    if plugins_dir is not None:
        dirs.append(plugins_dir)
    try:
        dirs.extend(Path(p) for p in site.getsitepackages())
    except Exception:
        pass
    try:
        user_site = site.getusersitepackages()
        if user_site:
            dirs.append(Path(user_site))
    except Exception:
        pass
    seen: set[str] = set()
    out: list[Path] = []
    for d in dirs:
        key = str(d).lower() if sys.platform == "win32" else str(d)
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


# ---------------------------------------------------------------------------
# Individual checks (21 total)
# ---------------------------------------------------------------------------


def _check_lock_upgrade_stale(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "lock.upgrade_stale"
    lock_path = Path(os.environ.get("FRACTALPUS_UPGRADE_LOCK") or (Path(tempfile.gettempdir()) / DEFAULT_UPGRADE_LOCK_NAME))
    if not lock_path.exists():
        return _make_check(cid, severity="WARN", status="ok", symptom="No upgrade lock present.", evidence={"lock_path": str(lock_path)})

    now = time.time()
    data, err = _read_json(lock_path)
    meta = data if isinstance(data, dict) else {}
    pid = meta.get("pid") if isinstance(meta.get("pid"), int) and not isinstance(meta.get("pid"), bool) else None
    started_at = meta.get("started_at")
    if isinstance(started_at, (int, float)) and not isinstance(started_at, bool):
        age = max(0.0, now - float(started_at))
    else:
        try:
            age = max(0.0, now - lock_path.stat().st_mtime)
        except OSError:
            age = 0.0

    stale = False
    reason = ""
    if pid is not None and pid != os.getpid() and not _is_pid_alive(pid):
        stale = True
        reason = f"holder pid {pid} is not running"
    elif age >= DEFAULT_STALE_TTL_SECONDS:
        stale = True
        reason = f"lock age {age:.1f}s >= {DEFAULT_STALE_TTL_SECONDS:.0f}s"

    ev = {"lock_path": str(lock_path), "pid": pid, "age_seconds": round(age, 1), "stale": stale, "parse_error": err}
    if not stale:
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=False,
            symptom=f"Active upgrade lock held by live PID {pid}.",
            root_cause="Another fractalpus upgrade is running.",
            evidence=ev,
            remediation="Wait for the active upgrade to finish before retrying.",
        )

    if ctx["apply_fix"]:
        try:
            lock_path.unlink()
            return _make_check(
                cid,
                severity="WARN",
                status="fixed",
                fixable=True,
                fixed=True,
                symptom=f"Removed stale upgrade lock ({reason}).",
                root_cause=reason,
                evidence=ev,
                remediation="",
            )
        except OSError as exc:
            ev["unlink_error"] = str(exc)

    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=True,
        symptom=f"Stale upgrade lock detected ({reason}).",
        root_cause=reason,
        evidence=ev,
        remediation="fractalpus doctor --fix --check lock.upgrade_stale",
    )


def _check_lock_pip_debris(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "lock.pip_debris"
    debris: list[Path] = []
    for sp_dir in _site_packages_dirs(ctx.get("plugins_dir")):
        try:
            with os.scandir(sp_dir) as it:
                for entry in it:
                    if _DEBRIS_RE.match(entry.name) and entry.is_dir(follow_symlinks=False):
                        debris.append(Path(entry.path))
        except OSError:
            continue

    if not debris:
        return _make_check(cid, severity="WARN", status="ok", symptom="No pip debris directories found.")

    removed: list[str] = []
    remaining: list[str] = []
    if ctx["apply_fix"]:
        for entry in debris:
            try:
                shutil.rmtree(entry)
                removed.append(str(entry))
            except OSError:
                remaining.append(str(entry))
        if not remaining:
            return _make_check(
                cid,
                severity="WARN",
                status="fixed",
                fixable=True,
                fixed=True,
                symptom=f"Removed {len(removed)} pip debris directorie(s).",
                root_cause="Interrupted pip install/upgrade left temp dist-info directories.",
                evidence={"removed": removed},
            )
    else:
        remaining = [str(p) for p in debris]

    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=True,
        symptom=f"Found {len(remaining)} pip debris directorie(s).",
        root_cause="Interrupted pip install/upgrade left temp dist-info directories.",
        evidence={"debris": remaining, "removed": removed},
        remediation="fractalpus doctor --fix --check lock.pip_debris",
    )


def _check_lease_ops_expired(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "lease.ops_expired"
    leases_dir = _resolve_ops_dir(repo_root) / "leases"
    if not leases_dir.is_dir():
        return _make_check(cid, severity="WARN", status="ok", symptom="No .ops/leases directory present.")

    now = _utc_now()
    expired: list[tuple[Path, dict[str, Any]]] = []
    active_count = 0
    for path in sorted(leases_dir.glob("*.json")):
        data, err = _read_json(path)
        if err or not isinstance(data, dict):
            continue
        if data.get("status") != "active":
            continue
        exp = _parse_iso(str(data.get("expires_at", "")))
        if exp is not None and exp <= now:
            expired.append((path, data))
        else:
            active_count += 1

    if not expired:
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            symptom=f"No expired active leases ({active_count} active).",
            evidence={"active_count": active_count},
        )

    if ctx["apply_fix"]:
        fixed_ids: list[str] = []
        for path, data in expired:
            updated = dict(data)
            updated["status"] = "expired"
            updated["expired_at"] = now.isoformat().replace("+00:00", "Z")
            try:
                _atomic_write_json(path, updated)
                fixed_ids.append(str(data.get("lease_id") or path.stem))
            except OSError:
                continue
        if len(fixed_ids) == len(expired):
            return _make_check(
                cid,
                severity="WARN",
                status="fixed",
                fixable=True,
                fixed=True,
                symptom=f"Marked {len(fixed_ids)} expired lease(s) as expired.",
                root_cause="Lease passed expires_at while status remained active.",
                evidence={"fixed_leases": fixed_ids, "active_count": active_count},
            )

    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=True,
        symptom=f"Found {len(expired)} expired active lease(s).",
        root_cause="Lease passed expires_at while status remained active.",
        evidence={"expired_leases": [p.name for p, _ in expired], "active_count": active_count},
        remediation="fractalpus doctor --fix --check lease.ops_expired",
    )


def _check_lease_heterarchy_audit(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "lease.heterarchy_audit"
    ops_dir = _resolve_ops_dir(repo_root)
    if not ops_dir.is_dir():
        return _make_check(
            cid,
            severity="INFO",
            status="ok",
            symptom="No .ops directory to audit.",
            evidence={"crlf_receipts": normalize_crlf_receipts(repo_root, dry_run=True)},
        )

    crlf_res = normalize_crlf_receipts(repo_root, dry_run=not ctx["apply_fix"])

    files = sorted(ops_dir.glob("heterarchy*.jsonl"))
    leases_dir = ops_dir / "leases"
    if leases_dir.is_dir():
        files.extend(sorted(leases_dir.glob("*.jsonl")))

    if not files:
        if ctx["apply_fix"] and crlf_res["normalized_files"]:
            return _make_check(
                cid,
                severity="INFO",
                status="fixed",
                fixable=True,
                fixed=True,
                symptom=(
                    f"Normalized CRLF line endings in {len(crlf_res['normalized_files'])} receipt JSONL file(s)."
                ),
                root_cause="Receipt JSONL files contained Windows CRLF line endings.",
                evidence={"files": [], "total_lines": 0, "bad_lines": 0, "crlf_receipts": crlf_res},
            )
        if not ctx["apply_fix"] and crlf_res["crlf_files"]:
            return _make_check(
                cid,
                severity="INFO",
                status="ok",
                fixable=True,
                fixed=False,
                symptom=(
                    "No heterarchy/lease JSONL logs found; "
                    f"{len(crlf_res['crlf_files'])} receipt JSONL file(s) contain CRLF line endings."
                ),
                root_cause="Receipt JSONL files contain Windows CRLF line endings.",
                evidence={"files": [], "total_lines": 0, "bad_lines": 0, "crlf_receipts": crlf_res},
                remediation="fractalpus doctor --fix --check lease.heterarchy_audit",
            )
        return _make_check(
            cid,
            severity="INFO",
            status="ok",
            symptom="No heterarchy/lease JSONL logs found.",
            evidence={"crlf_receipts": crlf_res},
        )

    total_lines = 0
    bad_lines = 0
    for path in files:
        try:
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                total_lines += 1
                try:
                    json.loads(stripped)
                except ValueError:
                    bad_lines += 1
        except OSError:
            continue

    ev = {
        "files": [p.name for p in files],
        "total_lines": total_lines,
        "bad_lines": bad_lines,
        "crlf_receipts": crlf_res,
    }
    if ctx["apply_fix"] and crlf_res["normalized_files"]:
        return _make_check(
            cid,
            severity="INFO",
            status="fixed",
            fixable=True,
            fixed=True,
            symptom=(
                f"Audited {len(files)} JSONL file(s): {total_lines} lines, {bad_lines} malformed; "
                f"normalized CRLF in {len(crlf_res['normalized_files'])} receipt file(s)."
            ),
            root_cause="Receipt JSONL files contained Windows CRLF line endings.",
            evidence=ev,
        )
    if not ctx["apply_fix"] and crlf_res["crlf_files"]:
        return _make_check(
            cid,
            severity="INFO",
            status="ok",
            fixable=True,
            fixed=False,
            symptom=(
                f"Audited {len(files)} JSONL file(s): {total_lines} lines, {bad_lines} malformed; "
                f"{len(crlf_res['crlf_files'])} receipt JSONL file(s) contain CRLF line endings."
            ),
            root_cause="Receipt JSONL files contain Windows CRLF line endings.",
            evidence=ev,
            remediation="fractalpus doctor --fix --check lease.heterarchy_audit",
        )

    return _make_check(
        cid,
        severity="INFO",
        status="ok",
        symptom=f"Audited {len(files)} JSONL file(s): {total_lines} lines, {bad_lines} malformed.",
        evidence=ev,
    )


def _check_parity_release_semver(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "parity.release_semver"
    versions: dict[str, str] = {}

    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            m = _PYPROJECT_VER_RE.search(pyproject.read_text(encoding="utf-8"))
            if m:
                versions["pyproject.toml"] = m.group(1).strip()
        except OSError:
            pass

    for rel in (".claude-plugin/plugin.json", ".codex-plugin/plugin.json", "plugin.json"):
        p = repo_root / rel
        if p.is_file():
            data, err = _read_json(p)
            if not err and isinstance(data, dict) and isinstance(data.get("version"), str):
                versions[rel] = data["version"].strip()

    if len(versions) <= 1:
        return _make_check(
            cid,
            severity="ERROR",
            status="ok",
            symptom="Release SemVer parity skipped/ok (<=1 manifest found).",
            evidence={"versions": versions},
        )

    unique = set(versions.values())
    if len(unique) == 1:
        ver = next(iter(unique))
        return _make_check(
            cid,
            severity="ERROR",
            status="ok",
            symptom=f"Release SemVer matches across {len(versions)} manifest(s) ({ver}).",
            evidence={"versions": versions},
        )

    return _make_check(
        cid,
        severity="ERROR",
        status="error",
        fixable=False,
        symptom=f"Release SemVer mismatch: {versions}",
        root_cause="Version bump was not applied consistently across all release manifests.",
        evidence={"versions": versions},
        remediation="Align version strings across all manifests (or run scripts/check_release_parity.py).",
    )


def _check_parity_live_runtime_plugin(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "parity.live_runtime_plugin"
    plugins_dir: Path | None = ctx.get("plugins_dir")
    targets = ["fractalpus.config.json", "hooks.json"]
    if plugins_dir is None or not plugins_dir.is_dir():
        return _make_check(
            cid,
            severity="ERROR",
            status="ok",
            symptom="No external plugins_dir specified; skipping 3-way runtime parity check.",
            evidence={"plugins_dir": str(plugins_dir) if plugins_dir else None},
        )

    mismatches: dict[str, dict[str, str]] = {}
    for rel in targets:
        repo_f = repo_root / rel
        plug_f = plugins_dir / rel
        if repo_f.is_file() and plug_f.is_file():
            h_repo = _sha256_file(repo_f)
            h_plug = _sha256_file(plug_f)
            if h_repo != h_plug:
                mismatches[rel] = {"repo": h_repo[:12], "plugin": h_plug[:12]}

    if not mismatches:
        return _make_check(
            cid,
            severity="ERROR",
            status="ok",
            symptom="Repo and plugin directory SHA-256 parity matches.",
            evidence={"plugins_dir": str(plugins_dir)},
        )

    return _make_check(
        cid,
        severity="ERROR",
        status="error",
        fixable=False,
        symptom=f"SHA-256 drift detected in {len(mismatches)} file(s): {', '.join(mismatches)}.",
        root_cause="Installed plugin copy differs from repository checkout.",
        evidence={"mismatches": mismatches, "plugins_dir": str(plugins_dir)},
        remediation="fractalpus upgrade",
    )


def _check_parity_plugin_root_order(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "parity.plugin_root_order"
    resolved_paths: str | None = None
    resolved_loader: str | None = None
    try:
        from fractalpus import _paths

        resolved_paths = str(_paths.get_plugin_root())
    except Exception:
        pass
    try:
        loader_path = repo_root / "scripts" / "config_loader.py"
        if loader_path.is_file():
            resolved_loader = str(repo_root)
    except Exception:
        pass

    if resolved_paths and resolved_loader:
        try:
            same = Path(resolved_paths).resolve() == Path(resolved_loader).resolve()
        except OSError:
            same = resolved_paths == resolved_loader
        if not same:
            return _make_check(
                cid,
                severity="WARN",
                status="warn",
                fixable=False,
                symptom="Plugin root resolution differs from repo scripts/config_loader location.",
                root_cause="Multiple Fractalpus installations or FRACTALPUS_ROOT override active.",
                evidence={"_paths_root": resolved_paths, "repo_root": resolved_loader},
                remediation="Verify FRACTALPUS_ROOT / PLUGIN_ROOT env vars point to the intended checkout.",
            )

    return _make_check(
        cid,
        severity="WARN",
        status="ok",
        symptom="Plugin root resolution order is consistent.",
        evidence={"_paths_root": resolved_paths, "repo_root": resolved_loader},
    )


def _detect_repo_version(repo_root: Path) -> tuple[str | None, str | None]:
    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            text = pyproject.read_text(encoding="utf-8")
            name_m = _PYPROJECT_NAME_RE.search(text)
            if name_m is not None and name_m.group(1).strip().lower() == "fractalpus":
                m = _PYPROJECT_VER_RE.search(text)
                if m:
                    return m.group(1).strip(), "pyproject.toml"
        except OSError:
            pass
    for rel in (".claude-plugin/plugin.json", ".codex-plugin/plugin.json", "plugin.json"):
        p = repo_root / rel
        if p.is_file():
            data, err = _read_json(p)
            if not err and isinstance(data, dict) and isinstance(data.get("version"), str):
                ver = data["version"].strip()
                if ver:
                    return ver, rel
    return None, None


_DEFAULT_MIN_UNIFIED_MCP_TOOLS = 20
_NATIVE_SUMS_FILENAMES: tuple[str, ...] = ("fractalpus-native-SHA256SUMS.txt", "SHA256SUMS.txt")
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})(?:\s+\*|\s+)(.+)$")


def _norm_semver(raw: str | None) -> str:
    return str(raw or "").strip().lstrip("vV")


def _lookup_native_sums_entry(binary_path: Path) -> tuple[str | None, str | None, str | None]:
    """Resolve expected SHA-256 for ``binary_path`` (preferring prefixed sums, falling back to ``SHA256SUMS.txt``).

    Returns ``(expected_sha256, source_filename, error)``.
    """
    parent = binary_path.parent
    target_names = {binary_path.name.lower()}
    found: dict[str, tuple[str, str]] = {}
    for fname in _NATIVE_SUMS_FILENAMES:
        sums_path = parent / fname
        if not sums_path.is_file():
            continue
        try:
            lines = sums_path.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeDecodeError, UnicodeError) as exc:
            return None, fname, f"read_error:{type(exc).__name__}"
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            m = _SHA256_LINE_RE.match(stripped)
            if not m:
                return None, fname, f"malformed_checksum_line:{fname}"
            digest = m.group(1).lower()
            entry_name = m.group(2).strip().removeprefix("./")
            if entry_name.lower() in target_names:
                if fname in found and found[fname][0] != digest:
                    return None, fname, f"duplicate_checksum_conflict:{fname}"
                found[fname] = (digest, fname)
    if len(found) == 2:
        d0 = found[_NATIVE_SUMS_FILENAMES[0]][0]
        d1 = found[_NATIVE_SUMS_FILENAMES[1]][0]
        if d0 != d1:
            return None, None, "checksum_manifest_conflict"
    for fname in _NATIVE_SUMS_FILENAMES:
        if fname in found:
            return found[fname][0], fname, None
    return None, None, None


def _probe_python_fractalpus_versions() -> list[dict[str, Any]]:
    """Discover local Python interpreters on PATH (deduplicated, no WindowsApps stubs) and read fractalpus version."""
    candidates: list[str] = [sys.executable]
    cmd = ["where.exe", "python"] if os.name == "nt" else ["which", "-a", "python3", "python"]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5.0,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0 and proc.stdout:
            candidates.extend(line.strip() for line in proc.stdout.splitlines() if line.strip())
    except (OSError, subprocess.TimeoutExpired):
        pass

    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    clean_env = dict(os.environ)
    clean_env["PYTHONPATH"] = ""
    for cand in candidates:
        if "windowsapps" in [p.lower() for p in Path(cand).parts]:
            continue
        try:
            canon = os.path.normcase(os.path.abspath(cand))
        except OSError:
            continue
        if canon in seen or not Path(cand).is_file():
            continue
        seen.add(canon)
        entry: dict[str, Any] = {"interpreter": os.path.abspath(cand), "version": None, "ok": False}
        try:
            probe = subprocess.run(
                [cand, "-B", "-c", "import fractalpus; print(getattr(fractalpus, '__version__', ''))"],
                cwd=tempfile.gettempdir(),
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=8.0,
                shell=False,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if probe.returncode == 0 and probe.stdout.strip():
                entry["version"] = probe.stdout.strip()
                entry["ok"] = True
            else:
                entry["error"] = (probe.stderr or probe.stdout or "import_failed").strip()[:160]
        except (OSError, subprocess.TimeoutExpired) as exc:
            entry["error"] = f"{type(exc).__name__}"
        results.append(entry)
    return results


def _find_native_binary(repo_root: Path) -> Path | None:
    bin_name = "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"
    which_hit = shutil.which(bin_name) or shutil.which("fractalpus-native")
    if which_hit and Path(which_hit).is_file():
        return Path(which_hit)
    candidates = [repo_root / ".ops" / "native" / bin_name]
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            candidates.append(Path(local_app) / "Programs" / "Fractalpus" / "bin" / bin_name)
            candidates.append(Path(local_app) / "fractalpus" / "bin" / bin_name)
    else:
        candidates.append(Path.home() / ".local" / "bin" / bin_name)
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _resolve_hook_canary_path(repo_root: Path, plugins_dir: Path | None) -> Path | None:
    candidates: list[Path] = []
    if plugins_dir is not None:
        candidates.append(plugins_dir / "fractalpus" / "fractalpus" / "hook_isolation_canary.py")
        candidates.append(plugins_dir / "fractalpus" / "hook_isolation_canary.py")
    candidates.append(repo_root / "fractalpus" / "hook_isolation_canary.py")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _inspect_smartscripts_summary(repo_root: Path) -> dict[str, Any]:
    ss_dir = _resolve_ops_dir(repo_root) / "smartscripts"
    if not ss_dir.is_dir():
        return {"present": False, "total": 0, "healthy": 0, "degraded": []}
    total = 0
    degraded: list[str] = []
    for skill_dir in sorted(p for p in ss_dir.iterdir() if p.is_dir()):
        active_data, active_err = _read_json(skill_dir / "active.json")
        health_data, health_err = _read_json(skill_dir / "health.json")
        active_obj = active_data if (not active_err and isinstance(active_data, dict)) else {}
        health_obj = health_data if (not health_err and isinstance(health_data, dict)) else {}
        active_ver = active_obj.get("active_version")
        manifest_path = skill_dir / (f"v{active_ver}.manifest.json" if active_ver else "v1.manifest.json")
        if not manifest_path.is_file():
            manifests = sorted(skill_dir.glob("v*.manifest.json"))
            manifest_path = manifests[-1] if manifests else manifest_path
        if not manifest_path.is_file() and not active_obj and not health_obj:
            continue
        total += 1
        states = {
            str(rec.get(k, "")).strip().lower()
            for rec in (health_obj, active_obj)
            for k in ("health_state", "skill_status", "status", "state")
        }
        m_data, m_err = _read_json(manifest_path) if manifest_path.is_file() else (None, None)
        is_bad = (
            bool(states & {"degraded", "quarantined", "retired", "invalid"})
            or health_obj.get("degraded") is True
            or active_obj.get("degraded") is True
            or (manifest_path.is_file() and (m_err is not None or not isinstance(m_data, dict) or m_data.get("degraded") is True))
        )
        if is_bad:
            degraded.append(skill_dir.name)
    return {"present": True, "total": total, "healthy": total - len(degraded), "degraded": degraded}


def audit_split_brain_parity(
    repo_root: Path | str,
    *,
    plugins_dir: Path | str | None = None,
    python_versions: list[dict[str, Any]] | None = None,
    plugin_version: str | None = None,
    native_binary: Path | str | None = None,
    mcp_status: dict[str, Any] | None = None,
    min_mcp_tools: int = _DEFAULT_MIN_UNIFIED_MCP_TOOLS,
) -> dict[str, Any]:
    """Read-only Full Parity Receipt checking Pythons, plugin, native binary, MCP, SmartScripts, and legacy config."""
    root = Path(repo_root).resolve()
    plug_dir = Path(plugins_dir).resolve() if plugins_dir is not None else None
    repo_ver, _repo_src = _detect_repo_version(root)
    expected_ver = _norm_semver(repo_ver)

    py_rows = python_versions if python_versions is not None else _probe_python_fractalpus_versions()
    py_vers = sorted({_norm_semver(r.get("version")) for r in py_rows if r.get("version")})

    resolved_plugin_ver = _norm_semver(plugin_version) if plugin_version is not None else ""
    plugin_json_path: Path | None = None
    if not resolved_plugin_ver and plug_dir is not None:
        for cand in (plug_dir / "fractalpus" / "plugin.json", plug_dir / "plugin.json"):
            if cand.is_file():
                data, err = _read_json(cand)
                if not err and isinstance(data, dict) and data.get("version"):
                    resolved_plugin_ver = _norm_semver(str(data["version"]))
                    plugin_json_path = cand
                    break

    native_path = Path(native_binary) if native_binary is not None else _find_native_binary(root)
    native_info: dict[str, Any] = {
        "present": bool(native_path is not None and native_path.is_file()),
        "path": str(native_path) if native_path is not None else None,
        "sha256_actual": None,
        "sha256_expected": None,
        "sums_file": None,
        "verified": False,
        "error": None,
    }
    if native_path is not None and native_path.is_file():
        try:
            actual_sha = _sha256_file(native_path).lower()
        except OSError as exc:
            native_info["error"] = f"read_error:{type(exc).__name__}"
        else:
            native_info["sha256_actual"] = actual_sha
            exp_sha, sums_file, sums_err = _lookup_native_sums_entry(native_path)
            native_info["sha256_expected"] = exp_sha
            native_info["sums_file"] = sums_file
            native_info["error"] = sums_err
            if sums_err is None and exp_sha is not None and actual_sha == exp_sha:
                native_info["verified"] = True
            elif sums_err is None and exp_sha is not None and actual_sha != exp_sha:
                native_info["error"] = "sha256_mismatch"
            elif sums_err is None and exp_sha is None:
                native_info["error"] = "checksum_missing"

    if mcp_status is not None:
        mcp_info = dict(mcp_status)
        mcp_info.setdefault("live_verified", True)
    else:
        mcp_info = {"tool_count": None, "repo_root": None, "source": "local_registry_unverified", "live_verified": False}
        try:
            from fractalpus.mcp_server import tools as _mcp_tools  # type: ignore[import-not-found]

            tool_list = _mcp_tools.list_tools() if hasattr(_mcp_tools, "list_tools") else None
            if isinstance(tool_list, list):
                mcp_info["local_registry_tool_count"] = len(tool_list)
        except Exception:
            pass

    ss_info = _inspect_smartscripts_summary(root)
    legacy_org_cfg = _resolve_ops_dir(root) / "ORG_CONFIG.json"
    canary_path = _resolve_hook_canary_path(root, plug_dir)
    canary_cmd = (
        f"python -I -S -B {canary_path} --strict"
        if canary_path is not None
        else "python -I -S -B <path-to-hook_isolation_canary.py> --strict"
    )

    mismatches: list[str] = []
    warnings: list[str] = []
    remediations: list[str] = []

    failed_py = [str(r.get("interpreter") or "unknown") for r in py_rows if not r.get("ok")]
    if failed_py:
        if python_versions is not None:
            mismatches.append(f"python_import_failed:{len(failed_py)}")
            remediations.append(
                f"Install/repair fractalpus on failing interpreter(s): {', '.join(failed_py)}."
            )
        else:
            # In ambient PATH scans (e.g., isolated wheel-smoke venvs), record uninstalled
            # secondary interpreters as warnings instead of hard-failing doctor.
            warnings.append(f"python_import_uninstalled:{len(failed_py)}")
            remediations.append(
                f"Optional: install/align fractalpus on secondary interpreter(s) if used by hooks/MCP: {', '.join(failed_py)}."
            )
    if len(py_vers) > 1:
        mismatches.append(f"python_version_split_brain:{','.join(py_vers)}")
        remediations.append(
            "Upgrade every Python on PATH (or run `install.ps1 -Rescue` / `install.sh --rescue`) so all interpreters report the same fractalpus version."
        )
    if expected_ver and py_vers and any(v != expected_ver for v in py_vers):
        mismatches.append(f"python_vs_repo_mismatch:py={','.join(py_vers)},repo={expected_ver}")
        remediations.append(
            f"Run `<python> -m pip install --force-reinstall --no-deps ...` or `fractalpus upgrade --from-github --latest --auto-upgrade` to align all Pythons to {expected_ver}."
        )
    if resolved_plugin_ver and py_vers and any(v != resolved_plugin_ver for v in py_vers):
        mismatches.append(f"plugin_vs_python_mismatch:plugin={resolved_plugin_ver},py={','.join(py_vers)}")
        remediations.append(
            "Re-sync plugin bundle and wheels together (`fractalpus upgrade --local-main` or `install.ps1 -Rescue` / `install.sh --rescue`)."
        )
    elif resolved_plugin_ver and expected_ver and resolved_plugin_ver != expected_ver:
        mismatches.append(f"plugin_vs_repo_mismatch:plugin={resolved_plugin_ver},repo={expected_ver}")
        remediations.append(
            f"Re-sync plugin manifest ({resolved_plugin_ver}) with repo version ({expected_ver})."
        )

    if native_info["error"] is not None:
        if native_info["error"] == "checksum_missing" and native_binary is None:
            warnings.append("native_binary_unverified:checksum_missing")
            remediations.append(
                "Add sidecar SHA256SUMS.txt or reinstall unified fractalpus-native via `install.ps1 -Targets native` / `install.sh --targets native`."
            )
        else:
            mismatches.append(f"native_binary_integrity:{native_info['error']}")
            remediations.append(
                "Reinstall unified fractalpus-native via `install.ps1 -Targets native` / `install.sh --targets native` (verifies fractalpus-native-SHA256SUMS.txt or SHA256SUMS.txt)."
            )

    tool_count = mcp_info.get("tool_count")
    if isinstance(tool_count, int) and not isinstance(tool_count, bool) and tool_count < min_mcp_tools:
        mismatches.append(f"mcp_stale_tool_count:{tool_count}<{min_mcp_tools}")
        remediations.append(
            "Recycle stale `fractalpus mcp serve` PIDs (never kill unrelated processes) and restart MCP on the upgraded wheel."
        )
    mcp_repo = mcp_info.get("repo_root")
    if isinstance(mcp_repo, str) and mcp_repo.strip():
        try:
            mcp_same = Path(mcp_repo).resolve() == root
        except OSError:
            mcp_same = os.path.normcase(mcp_repo.strip()) == os.path.normcase(str(root))
        if not mcp_same:
            mismatches.append(f"mcp_repo_root_mismatch:{mcp_repo}")
            remediations.append(
                f"Point MCP workspace root (FRACTALPUS_WORKSPACE_ROOT / roots/list) to {root}."
            )

    if ss_info["degraded"]:
        mismatches.append(f"smartscripts_degraded:{','.join(ss_info['degraded'])}")
        remediations.append(
            "Run `python -B -c \"import pathlib; from fractalpus.smartscripts.fleet_starter_pack import run_smartscript_canary; print(run_smartscript_canary(pathlib.Path('.'), heal=True))\"` to repair degraded SmartScripts."
        )
    if legacy_org_cfg.is_file():
        mismatches.append("legacy_org_config_present")
        remediations.append("Run `fractalpus upgrade --migrate-legacy` to migrate .ops/ORG_CONFIG.json.")

    remediations.append(f"Verify hooks outside site-packages: `{canary_cmd}` (never use `-m` with `-S`).")

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": len(mismatches) == 0,
        "repo_root": str(root),
        "expected_version": expected_ver or None,
        "pythons": py_rows,
        "python_versions_seen": py_vers,
        "plugin": {"version": resolved_plugin_ver or None, "plugin_json": str(plugin_json_path) if plugin_json_path else None},
        "native_binary": native_info,
        "mcp": mcp_info,
        "smartscripts": ss_info,
        "legacy_org_config": legacy_org_cfg.is_file(),
        "hook_canary_command": canary_cmd,
        "mismatches": mismatches,
        "warnings": warnings,
        "remediations": remediations,
    }


def _check_parity_split_brain(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "parity.split_brain"
    receipt = audit_split_brain_parity(
        repo_root,
        plugins_dir=ctx.get("plugins_dir"),
        native_binary=ctx.get("native_bin"),
        mcp_status=ctx.get("mcp_status"),
    )
    if receipt["ok"] and not receipt.get("warnings"):
        return _make_check(
            cid,
            severity="ERROR",
            status="ok",
            symptom=(
                f"Parity OK (pythons={receipt['python_versions_seen'] or ['none']}, "
                f"plugin={receipt['plugin']['version'] or 'none'}, "
                f"native={'verified' if receipt['native_binary']['verified'] else ('present' if receipt['native_binary']['present'] else 'absent')}, "
                f"mcp_tools={receipt['mcp'].get('tool_count')})."
            ),
            evidence=receipt,
        )
    if receipt["ok"] and receipt.get("warnings"):
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=False,
            symptom=f"Parity OK with warning(s): {', '.join(receipt['warnings'])}",
            root_cause="Ambient interpreter or unverified native binary without sidecar SHA256SUMS.txt detected.",
            evidence=receipt,
            remediation=" ".join(receipt["remediations"]),
        )
    return _make_check(
        cid,
        severity="ERROR",
        status="error",
        fixable=False,
        symptom=f"Split-brain detected ({len(receipt['mismatches'])} issue(s)): {', '.join(receipt['mismatches'])}",
        root_cause="One or more runtime components (Python interpreters, plugin, native binary, MCP server, SmartScripts, or legacy config) disagree.",
        evidence=receipt,
        remediation=" ".join(receipt["remediations"]),
    )


def _check_parity_ops_lock_json(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "parity.ops_lock_json"
    ops_dir = _resolve_ops_dir(repo_root, filename="fractalpus.lock.json")
    lock_path = ops_dir / "fractalpus.lock.json"

    if not ops_dir.is_dir():
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            symptom="No .ops/ directory present; skipping .ops/fractalpus.lock.json parity check.",
            evidence={"ops_exists": False, "lock_path": str(lock_path)},
        )

    expected_version, version_source = _detect_repo_version(repo_root)
    version_keys = ("installed_version", "version", "fractalpus_version", "plugin_version")
    issue: str | None = None
    data: Any = None
    err: str | None = None
    mismatches: dict[str, str] = {}

    if not lock_path.is_file():
        issue = "missing"
    else:
        data, err = _read_json(lock_path)
        if err or not isinstance(data, dict):
            issue = "malformed"
        elif expected_version is not None:
            present_versions = {
                k: data[k].strip()
                for k in version_keys
                if isinstance(data.get(k), str) and data[k].strip()
            }
            if not present_versions:
                issue = "missing_version"
            else:
                mismatches = {k: v for k, v in present_versions.items() if v != expected_version}
                if mismatches:
                    issue = "version_drift"

    if issue is None:
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            symptom=(
                f".ops/fractalpus.lock.json matches {version_source} ({expected_version})."
                if expected_version
                else ".ops/fractalpus.lock.json is valid JSON (no repo manifest version found to compare)."
            ),
            evidence={
                "lock_path": str(lock_path),
                "expected_version": expected_version,
                "version_source": version_source,
            },
        )

    if ctx["apply_fix"]:
        repaired: dict[str, Any] = dict(data) if isinstance(data, dict) else {}
        if not isinstance(repaired.get("schema_version"), str) or not repaired["schema_version"].strip():
            repaired["schema_version"] = SCHEMA_VERSION
        if expected_version is not None:
            updated_any = False
            for k in version_keys:
                if k in repaired and isinstance(repaired[k], str):
                    repaired[k] = expected_version
                    updated_any = True
            if not updated_any or "installed_version" not in repaired:
                repaired["installed_version"] = expected_version
        repaired["updated_at"] = _utc_now().isoformat().replace("+00:00", "Z")
        _atomic_write_json(lock_path, repaired)
        return _make_check(
            cid,
            severity="WARN",
            status="fixed",
            fixable=True,
            fixed=True,
            symptom=f"Repaired .ops/fractalpus.lock.json ({issue}) -> {expected_version or 'valid JSON'}.",
            root_cause=f".ops/fractalpus.lock.json had issue: {issue}.",
            evidence={
                "lock_path": str(lock_path),
                "issue": issue,
                "expected_version": expected_version,
                "version_source": version_source,
                "mismatches": mismatches,
            },
        )

    if issue == "missing":
        symptom = ".ops/fractalpus.lock.json is missing."
        root_cause = "Repository .ops/ directory exists without a synced fractalpus.lock.json."
    elif issue == "malformed":
        symptom = f".ops/fractalpus.lock.json is malformed JSON ({err or 'expected JSON object'})."
        root_cause = "Lockfile could not be parsed as a valid JSON object."
    elif issue == "missing_version":
        symptom = f".ops/fractalpus.lock.json has no version metadata (expected {expected_version} from {version_source})."
        root_cause = "Lockfile does not record installed_version/version matching the repo manifest."
    else:
        symptom = f".ops/fractalpus.lock.json version drift: {mismatches} != {expected_version} ({version_source})."
        root_cause = "Lockfile version does not match the repository manifest SemVer."

    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=True,
        symptom=symptom,
        root_cause=root_cause,
        evidence={
            "lock_path": str(lock_path),
            "issue": issue,
            "expected_version": expected_version,
            "version_source": version_source,
            "mismatches": mismatches,
            "parse_error": err,
        },
        remediation="fractalpus doctor --fix --check parity.ops_lock_json (or run fractalpus upgrade).",
    )


def _check_plugin_legacy_conflicts(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "plugin.legacy_conflicts"
    conflicts: list[str] = []
    corrupt_plugins: list[dict[str, str]] = []
    manifest_relpaths = (
        Path("plugin.json"),
        Path(".claude-plugin") / "plugin.json",
        Path(".codex-plugin") / "plugin.json",
    )
    scan_dirs: list[Path] = []
    if ctx.get("plugins_dir") is not None:
        scan_dirs.append(ctx["plugins_dir"])
    for base in scan_dirs:
        if not base.is_dir():
            continue
        try:
            for entry in base.iterdir():
                if "megaultraswarm" in entry.name.lower():
                    conflicts.append(str(entry))
                if not entry.is_dir():
                    continue
                if entry.name == "fractalpus" or entry.name.startswith("."):
                    continue
                for rel in manifest_relpaths:
                    manifest = entry / rel
                    if not manifest.exists():
                        continue
                    try:
                        raw = manifest.read_text(encoding="utf-8")
                        parsed = json.loads(raw)
                    except (json.JSONDecodeError, OSError) as exc:
                        corrupt_plugins.append({"path": str(manifest), "error": str(exc)})
                        continue
                    if not isinstance(parsed, dict):
                        corrupt_plugins.append(
                            {
                                "path": str(manifest),
                                "error": f"expected JSON object root, got {type(parsed).__name__}",
                            }
                        )
        except OSError:
            continue

    if not conflicts and not corrupt_plugins:
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            destructive=False,
            symptom="No legacy megaultraswarm plugin conflicts or corrupt manifests detected.",
        )

    corrupt_paths = [item["path"] for item in corrupt_plugins]
    symptom_parts: list[str] = []
    root_cause_parts: list[str] = []
    evidence: dict[str, Any] = {}
    remediation_parts: list[str] = []

    if conflicts:
        evidence["conflicts"] = conflicts
        symptom_parts.append(f"Found {len(conflicts)} legacy plugin conflict(s)")
        root_cause_parts.append("Legacy megaultraswarm installation coexists with Fractalpus.")
        remediation_parts.append("fractalpus doctor --fix --yes --check plugin.legacy_conflicts")
    if corrupt_plugins:
        evidence["corrupt_plugins"] = corrupt_plugins
        symptom_parts.append(
            f"Found {len(corrupt_plugins)} corrupt plugin manifest(s): {', '.join(corrupt_paths)}"
        )
        root_cause_parts.append(
            "One or more non-fractalpus plugin.json manifests contain invalid JSON, are unreadable, or do not have a JSON object root."
        )
        remediation_parts.append(
            "Inspect and repair or remove the corrupt plugin.json file(s) manually (not auto-deleted by --fix)."
        )

    if conflicts and ctx["apply_fix"] and not ctx["yes"]:
        return _make_check(
            cid,
            severity="WARN",
            status="confirm_required",
            fixable=True,
            destructive=True,
            symptom=f"{'; '.join(symptom_parts)}; legacy removal requires --yes.",
            root_cause=" ".join(root_cause_parts),
            evidence=evidence,
            remediation=" ".join(remediation_parts),
        )

    if conflicts:
        return _make_check(
            cid,
            severity="WARN",
            status="confirm_required" if ctx["yes"] is False else "warn",
            fixable=True,
            destructive=True,
            symptom=f"{'; '.join(symptom_parts)}.",
            root_cause=" ".join(root_cause_parts),
            evidence=evidence,
            remediation=" ".join(remediation_parts),
        )

    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=False,
        destructive=False,
        symptom=f"{'; '.join(symptom_parts)}.",
        root_cause=" ".join(root_cause_parts),
        evidence=evidence,
        remediation=" ".join(remediation_parts),
    )


def _collect_hook_commands(hooks_json: dict[str, Any]) -> list[tuple[str, bool, str]]:
    out: list[tuple[str, bool, str]] = []
    for name, entry in hooks_json.items():
        if not isinstance(entry, dict):
            continue
        enabled = bool(entry.get("enabled", True))
        for _event, items in entry.items():
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                if isinstance(item.get("command"), str):
                    out.append((name, enabled, item["command"]))
                nested = item.get("hooks")
                if isinstance(nested, list):
                    for sub in nested:
                        if isinstance(sub, dict) and isinstance(sub.get("command"), str):
                            out.append((name, enabled, sub["command"]))
    return out


def _check_hooks_registration(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "hooks.registration"
    hooks_dir = repo_root / "hooks"
    hooks_file = repo_root / "hooks.json"
    if not hooks_dir.is_dir() and not hooks_file.is_file():
        return _make_check(cid, severity="ERROR", status="ok", symptom="No hooks/ or hooks.json present.")
    if not hooks_file.is_file():
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom="hooks/ exists but hooks.json is missing.",
            root_cause="Missing hook registration manifest.",
            remediation="Restore hooks.json at the repository root.",
        )

    data, err = _read_json(hooks_file)
    if err or not isinstance(data, dict):
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom=f"hooks.json is invalid JSON ({err}).",
            root_cause="Malformed hooks.json.",
            remediation="Fix JSON syntax in hooks.json.",
        )

    registered: set[str] = set()
    disabled: list[str] = []
    for name, enabled, cmd in _collect_hook_commands(data):
        for m in _HOOK_SCRIPT_RE.finditer(cmd):
            registered.add(m.group(1))
            if not enabled:
                disabled.append(f"{name}:{m.group(1)}")

    on_disk = (
        sorted(
            p.name
            for p in hooks_dir.glob("*.py")
            if not p.name.startswith("_") and p.name not in _DELEGATED_HOOK_SCRIPTS
        )
        if hooks_dir.is_dir()
        else []
    )
    missing = [name for name in on_disk if name not in registered]
    if missing or disabled:
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom=f"Hook registration issue: missing={missing}, disabled={disabled}",
            root_cause="One or more hook scripts are not registered/enabled in hooks.json.",
            evidence={"missing": missing, "disabled": disabled, "registered": sorted(registered)},
            remediation="Register and enable all hooks/*.py entries in hooks.json.",
        )

    return _make_check(
        cid,
        severity="ERROR",
        status="ok",
        symptom=f"All {len(on_disk)} hook script(s) registered and enabled.",
        evidence={"count": len(on_disk)},
    )


def _check_hooks_hash_runtime(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "hooks.hash_runtime"
    hooks_file = repo_root / "hooks.json"
    if not hooks_file.is_file():
        return _make_check(cid, severity="ERROR", status="ok", symptom="No hooks.json present.")

    data, err = _read_json(hooks_file)
    if err or not isinstance(data, dict):
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom=f"hooks.json cannot be parsed ({err}).",
            root_cause="Malformed hooks.json.",
            remediation="Fix JSON syntax in hooks.json.",
        )

    checked: set[str] = set()
    missing_files: list[str] = []
    syntax_errors: dict[str, str] = {}
    for _name, _enabled, cmd in _collect_hook_commands(data):
        for m in _HOOK_SCRIPT_RE.finditer(cmd):
            script_name = m.group(1)
            if script_name in checked:
                continue
            checked.add(script_name)
            path = repo_root / "hooks" / script_name
            if not path.is_file():
                missing_files.append(script_name)
                continue
            try:
                src = path.read_text(encoding="utf-8")
                ast.parse(src, filename=str(path))
            except SyntaxError as exc:
                syntax_errors[script_name] = f"line {exc.lineno}: {exc.msg}"
            except OSError as exc:
                syntax_errors[script_name] = str(exc)

    if missing_files or syntax_errors:
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            symptom=f"Hook runtime issue: missing={missing_files}, syntax_errors={list(syntax_errors)}",
            root_cause="Registered hook script is missing or fails AST syntax check.",
            evidence={"missing_files": missing_files, "syntax_errors": syntax_errors},
            remediation="Restore missing hook files and fix any Python syntax errors.",
        )

    return _make_check(
        cid,
        severity="ERROR",
        status="ok",
        symptom=f"Verified {len(checked)} registered hook script(s) exist and parse cleanly.",
        evidence={"checked": sorted(checked)},
    )


def _check_shifts_orphaned_cards(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "shifts.orphaned_cards"
    shifts_dir = _resolve_ops_dir(repo_root) / "shifts"
    if not shifts_dir.is_dir():
        return _make_check(cid, severity="WARN", status="ok", symptom="No .ops/shifts directory present.")

    orphaned: list[str] = []
    for path in sorted(shifts_dir.glob("*.json")):
        data, err = _read_json(path)
        if err or not isinstance(data, dict):
            continue
        if data.get("status") == "active" and data.get("orphaned") is True:
            orphaned.append(path.name)

    if not orphaned:
        return _make_check(cid, severity="WARN", status="ok", symptom="No orphaned active shift cards found.")

    if ctx["apply_fix"] and not ctx["yes"]:
        return _make_check(
            cid,
            severity="WARN",
            status="confirm_required",
            fixable=True,
            destructive=True,
            symptom=f"Found {len(orphaned)} orphaned shift card(s); cleanup requires --yes.",
            root_cause="Shift card remained marked active after parent exited.",
            evidence={"orphaned": orphaned},
            remediation="fractalpus doctor --fix --yes --check shifts.orphaned_cards",
        )

    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=True,
        destructive=True,
        symptom=f"Found {len(orphaned)} orphaned shift card(s).",
        root_cause="Shift card remained marked active after parent exited.",
        evidence={"orphaned": orphaned},
        remediation="fractalpus doctor --fix --yes --check shifts.orphaned_cards",
    )


def _check_worktree_stale_merged(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "worktree.stale_merged"
    # Lazy import to avoid circular/parallel build dependency on worktree_ops.py.
    try:
        from fractalpus import worktree_ops  # type: ignore[import-not-found]
    except ImportError:
        worktree_ops = None

    if ctx["apply_fix"] and worktree_ops is not None:
        try:
            res = worktree_ops.gc_worktrees(
                repo_root=repo_root,
                apply=True,
                stale_hours=24,
                max_remove=10,
                prune=True,
            )
            return _make_check(
                cid,
                severity="WARN",
                status="fixed",
                fixable=True,
                fixed=True,
                symptom="Executed bounded worktree GC via worktree_ops.",
                evidence=res if isinstance(res, dict) else {"result": res},
            )
        except Exception as exc:
            return _make_check(
                cid,
                severity="WARN",
                status="warn",
                symptom=f"worktree_ops check failed gracefully: {exc}",
                evidence={"error": str(exc)},
                remediation="Run `git worktree list` to inspect worktrees manually.",
            )

    # Fast read-only count via `git worktree list --porcelain` (never runs full GC scan).
    linked_count = 0
    try:
        proc = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            entries = [line for line in proc.stdout.splitlines() if line.startswith("worktree ")]
            linked_count = max(0, len(entries) - 1)
    except Exception:
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            symptom="worktree_ops unavailable and git worktree query skipped.",
            evidence={"worktree_ops_available": worktree_ops is not None},
        )

    ev: dict[str, Any] = {
        "linked_worktrees": linked_count,
        "worktree_ops_available": worktree_ops is not None,
    }
    if worktree_ops is None:
        ev["fallback"] = True

    if linked_count > DEFAULT_WORKTREE_ALERT_THRESHOLD:
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=worktree_ops is not None,
            symptom=f"High linked worktree count ({linked_count} > {DEFAULT_WORKTREE_ALERT_THRESHOLD}).",
            root_cause="Accumulated linked worktrees.",
            evidence=ev,
            remediation="fractalpus doctor --fix --check worktree.stale_merged" if worktree_ops is not None else "git worktree prune",
        )

    return _make_check(
        cid,
        severity="WARN",
        status="ok",
        symptom=f"Linked worktree count healthy ({linked_count}).",
        evidence=ev,
    )


def _check_train_hygiene(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "train.hygiene"
    ops_dir = _resolve_ops_dir(repo_root)
    found: list[str] = []
    if ops_dir.is_dir():
        for pattern in ("*train*.lock", "*train*.wal"):
            found.extend(p.name for p in sorted(ops_dir.glob(pattern)))
    if not found:
        return _make_check(cid, severity="WARN", status="ok", symptom="No stale train lock or WAL files found.")
    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=False,
        symptom=f"Found {len(found)} train lock/WAL file(s): {', '.join(found)}.",
        root_cause="Previous merge-train or release-train run did not clean up lock/WAL artifacts.",
        evidence={"files": found},
        remediation="Verify no train is active, then remove stale files under .ops/.",
    )


def _check_config_schema_valid(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "config.schema_valid"
    errors: dict[str, str] = {}
    checked: list[str] = []
    targets = (
        ("fractalpus.config.json", repo_root / "fractalpus.config.json"),
        (".ops/fractalpus.json", _resolve_ops_dir(repo_root, filename="fractalpus.json") / "fractalpus.json"),
    )
    for rel, path in targets:
        if not path.is_file():
            continue
        checked.append(rel)
        data, err = _read_json(path)
        if err:
            errors[rel] = err
        elif not isinstance(data, dict):
            errors[rel] = "top-level JSON value must be an object"

    topo_audit = audit_topology_parallelism(repo_root)
    gh_audit = audit_ghost_hands_readiness(repo_root)

    if errors:
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            fixable=False,
            symptom=f"Invalid config JSON: {errors}",
            root_cause="Syntax error or non-object top-level structure in config file.",
            evidence={
                "errors": errors,
                "checked": checked,
                "topology_parallelism": topo_audit,
                "ghost_hands": gh_audit,
            },
            remediation="Fix the JSON syntax/structure in the reported config file(s).",
        )

    return _make_check(
        cid,
        severity="ERROR",
        status="ok",
        symptom=f"Validated {len(checked)} config file(s); topology parallelism: {topo_audit['summary']}.",
        evidence={
            "checked": checked,
            "topology_parallelism": topo_audit,
            "ghost_hands": gh_audit,
        },
    )


def _extract_bm_str_list(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, str):
            cleaned = item.strip().lower()
            if cleaned and cleaned not in out:
                out.append(cleaned)
    return out


def _union_bm_str_list(base: list[str], extra: list[str]) -> list[str]:
    merged: list[str] = []
    for src in (base, extra):
        for item in src:
            cleaned = item.strip().lower()
            if cleaned and cleaned not in merged:
                merged.append(cleaned)
    return merged


def _normalize_allow_overrides(raw: Any) -> list[str] | dict[str, list[str]]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return _extract_bm_str_list(raw)
    if isinstance(raw, dict):
        out: dict[str, list[str]] = {}
        for k, v in raw.items():
            key = str(k).strip().lower()
            if not key:
                continue
            out[key] = _extract_bm_str_list(v)
        return out
    return []


def _normalize_banned_models_layer(raw: Any) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "mode": "merge",
        "universal_substrings": [],
        "child_only_substrings": [],
        "unban_substrings": [],
        "child_only_unban_substrings": [],
        "allow_overrides": [],
    }
    if raw is None:
        return empty
    if isinstance(raw, (list, tuple)):
        return {
            "mode": "merge",
            "universal_substrings": _extract_bm_str_list(raw),
            "child_only_substrings": [],
            "unban_substrings": [],
            "child_only_unban_substrings": [],
            "allow_overrides": [],
        }
    if not isinstance(raw, dict):
        return empty
    raw_mode = raw.get("mode", "merge")
    if isinstance(raw_mode, str):
        mode = raw_mode.strip().lower() or "merge"
    else:
        mode = "merge"
    if mode not in ("merge", "replace"):
        mode = "merge"
    return {
        "mode": mode,
        "universal_substrings": _extract_bm_str_list(raw.get("universal_substrings")),
        "child_only_substrings": _extract_bm_str_list(raw.get("child_only_substrings")),
        "unban_substrings": _extract_bm_str_list(raw.get("unban_substrings")),
        "child_only_unban_substrings": _extract_bm_str_list(raw.get("child_only_unban_substrings")),
        "allow_overrides": _normalize_allow_overrides(raw.get("allow_overrides")),
    }


def _apply_banned_models_layer(base_raw: Any, override_raw: Any) -> dict[str, Any]:
    norm_base = _normalize_banned_models_layer(base_raw)
    norm_ov = _normalize_banned_models_layer(override_raw)
    if norm_ov["mode"] == "replace":
        univ = list(norm_ov["universal_substrings"])
        child = list(norm_ov["child_only_substrings"])
        base_ov_allow = norm_ov["allow_overrides"]
        if isinstance(base_ov_allow, dict):
            allow: list[str] | dict[str, list[str]] = {k: list(v) for k, v in base_ov_allow.items()}
        else:
            allow = list(base_ov_allow)
    else:
        univ = _union_bm_str_list(norm_base["universal_substrings"], norm_ov["universal_substrings"])
        child = _union_bm_str_list(norm_base["child_only_substrings"], norm_ov["child_only_substrings"])
        base_allow = norm_base["allow_overrides"]
        ov_allow = norm_ov["allow_overrides"]
        if isinstance(base_allow, dict) and isinstance(ov_allow, dict):
            allow_dict: dict[str, list[str]] = {k: list(v) for k, v in base_allow.items()}
            for k, v in ov_allow.items():
                allow_dict[k] = _union_bm_str_list(allow_dict.get(k, []), v)
            allow = allow_dict
        elif isinstance(base_allow, dict) and isinstance(ov_allow, list):
            allow_dict = {k: list(v) for k, v in base_allow.items()}
            if ov_allow:
                allow_dict["*"] = _union_bm_str_list(allow_dict.get("*", []), ov_allow)
            allow = allow_dict
        elif isinstance(base_allow, list) and isinstance(ov_allow, dict):
            allow_dict = {k: list(v) for k, v in ov_allow.items()}
            if base_allow:
                allow_dict["*"] = _union_bm_str_list(allow_dict.get("*", []), base_allow)
            allow = allow_dict
        else:
            allow = _union_bm_str_list(base_allow, ov_allow)
    unban_all = set(norm_ov["unban_substrings"])
    if unban_all:
        univ = [s for s in univ if s not in unban_all]
        child = [s for s in child if s not in unban_all]
    unban_child = set(norm_ov["child_only_unban_substrings"])
    if unban_child:
        child = [s for s in child if s not in unban_child]
    return {
        "mode": norm_ov["mode"],
        "universal_substrings": univ,
        "child_only_substrings": child,
        "unban_substrings": [],
        "child_only_unban_substrings": [],
        "allow_overrides": allow,
    }


def _is_model_banned_by_policy(model: str, tier: str, policy: dict[str, Any]) -> tuple[bool, str | None]:
    raw = str(model or "").strip()
    if not raw:
        return False, None
    model_low = raw.lower()
    tier_low = str(tier or "").strip().lower()
    allow_l0 = tier_low == "l0"

    allow_ov = policy.get("allow_overrides")
    allow_set: set[str] = set()
    if isinstance(allow_ov, list):
        allow_set.update(s.strip().lower() for s in allow_ov if isinstance(s, str) and s.strip())
    elif isinstance(allow_ov, dict):
        for key in ("*", tier_low):
            entries = allow_ov.get(key)
            if isinstance(entries, list):
                allow_set.update(s.strip().lower() for s in entries if isinstance(s, str) and s.strip())
    if model_low in allow_set:
        return False, None

    subs: list[str] = list(policy.get("universal_substrings") or [])
    if not allow_l0:
        subs.extend(policy.get("child_only_substrings") or [])
    for sub in dict.fromkeys(subs):
        if sub and sub in model_low:
            return True, sub
    return False, None


def _pick_allowed_replacement_model(
    tier: str,
    policy: dict[str, Any],
    effective_models: dict[str, Any],
) -> str:
    tier_low = str(tier or "").strip().lower()
    preferred = _DEFAULT_TIER_REPLACEMENTS.get(tier_low, "gemini-helium-high")

    if tier_low == "l0":
        allowlist_key = "allowed_l0_models"
    elif tier_low == "peer_sniper":
        allowlist_key = "allowed_peer_sniper_models"
    else:
        allowlist_key = "allowed_child_models"

    raw_allowlist = effective_models.get(allowlist_key)
    allowlist: list[str] = []
    if isinstance(raw_allowlist, list):
        for item in raw_allowlist:
            if isinstance(item, str) and item.strip():
                allowlist.append(item.strip())

    if allowlist:
        unbanned_allow = [m for m in allowlist if not _is_model_banned_by_policy(m, tier_low, policy)[0]]
        if preferred in unbanned_allow:
            return preferred
        if unbanned_allow:
            return unbanned_allow[0]

    if not _is_model_banned_by_policy(preferred, tier_low, policy)[0]:
        return preferred

    for cand in _FALLBACK_ALLOWED_MODELS:
        if not _is_model_banned_by_policy(cand, tier_low, policy)[0]:
            return cand
    return preferred


def _check_config_banned_models(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "config.banned_models"
    policy: dict[str, Any] = {
        "mode": "merge",
        "universal_substrings": list(_DEFAULT_UNIVERSAL_BANNED_MODELS),
        "child_only_substrings": list(_DEFAULT_CHILD_ONLY_BANNED_MODELS),
        "unban_substrings": [],
        "child_only_unban_substrings": [],
        "allow_overrides": [],
    }
    effective_models: dict[str, Any] = {}
    override_layers: list[tuple[str, dict[str, Any]]] = []

    candidates: list[tuple[str, Path]] = [
        ("fractalpus.config.json", repo_root / "fractalpus.config.json"),
    ]
    primary_root = _resolve_primary_repo_root(repo_root)
    for fname in ("fractalpus.json", "fractalpus.local.json"):
        rel = f".ops/{fname}"
        resolved_path = _resolve_ops_dir(repo_root, filename=fname) / fname
        if primary_root is not None:
            primary_path = primary_root / ".ops" / fname
            if primary_path.is_file():
                try:
                    same = primary_path.resolve() == resolved_path.resolve()
                except OSError:
                    same = primary_path == resolved_path
                if not same:
                    candidates.append((rel, primary_path))
        candidates.append((rel, resolved_path))

    for rel, path in candidates:
        if not path.is_file():
            continue
        data, err = _read_json(path)
        if err or not isinstance(data, dict):
            continue
        if "banned_models" in data and data["banned_models"] is not None:
            policy = _apply_banned_models_layer(policy, data["banned_models"])
        models = data.get("models")
        if isinstance(models, dict):
            for k, v in models.items():
                if v is not None:
                    effective_models[k] = v
        if rel != "fractalpus.config.json":
            override_layers.append((rel, data))

    violations: list[dict[str, str]] = []
    flagged_tiers: list[str] = []
    has_non_tier_violation = False

    for rel, data in override_layers:
        if "banned_models" in data and data["banned_models"] is None:
            violations.append({"file": rel, "field": "banned_models", "value": "null"})
            has_non_tier_violation = True
        models = data.get("models")
        if isinstance(models, dict):
            for tier, val in models.items():
                tier_low = str(tier).strip().lower()
                if val is None:
                    violations.append({"file": rel, "field": f"models.{tier}", "value": "null"})
                    if tier_low in _KNOWN_CLI_MODEL_TIERS:
                        if tier_low not in flagged_tiers:
                            flagged_tiers.append(tier_low)
                    else:
                        has_non_tier_violation = True
                elif isinstance(val, str):
                    if tier_low in _NON_MODEL_CONFIG_KEYS or tier_low.startswith("allowed_"):
                        continue
                    if not val.strip():
                        continue
                    banned, matched = _is_model_banned_by_policy(val, tier_low, policy)
                    if banned:
                        entry = {"file": rel, "field": f"models.{tier}", "value": val}
                        if matched:
                            entry["matched"] = matched
                        violations.append(entry)
                        if tier_low in _KNOWN_CLI_MODEL_TIERS:
                            if tier_low not in flagged_tiers:
                                flagged_tiers.append(tier_low)
                        else:
                            has_non_tier_violation = True

    if violations:
        remediation_parts: list[str] = []
        for tier_low in flagged_tiers:
            flag = f"--{tier_low.replace('_', '-')}"
            replacement = _pick_allowed_replacement_model(tier_low, policy, effective_models)
            remediation_parts.append(f"fractalpus models set {flag} {replacement}")
        if has_non_tier_violation or not remediation_parts:
            remediation_parts.append("Remove banned model or null overrides from .ops/fractalpus*.json.")
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            fixable=False,
            symptom=f"Found {len(violations)} banned model or null override(s).",
            root_cause="Config overrides reference a banned model or set banned_models/tier to null.",
            evidence={"violations": violations},
            remediation="; ".join(remediation_parts),
        )

    return _make_check(cid, severity="ERROR", status="ok", symptom="No banned model or null overrides detected.")


def _check_config_local_gitignored(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "config.local_gitignored"
    hard_privacy = _audit_hard_privacy_gitignore(repo_root)
    local_cfg = _resolve_ops_dir(repo_root, filename="fractalpus.local.json") / "fractalpus.local.json"
    if not local_cfg.is_file():
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            symptom="No .ops/fractalpus.local.json present.",
            evidence={"hard_privacy_gitignore": hard_privacy},
        )

    owner_root = local_cfg.parent.parent
    gitignore = owner_root / ".gitignore"
    entry = ".ops/fractalpus.local.json"
    covered = False
    if gitignore.is_file():
        try:
            for raw_line in gitignore.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("!"):
                    neg = line[1:].strip()
                    if neg in _LOCAL_CONFIG_GITIGNORE_PATTERNS:
                        covered = False
                    continue
                if line in _LOCAL_CONFIG_GITIGNORE_PATTERNS:
                    covered = True
        except OSError:
            pass

    if not covered:
        try:
            proc = subprocess.run(
                ["git", "-C", str(owner_root), "check-ignore", "-q", entry],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0:
                covered = True
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            pass

    if covered:
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            symptom=".ops/fractalpus.local.json is covered by .gitignore.",
            evidence={"hard_privacy_gitignore": hard_privacy},
        )

    if ctx["apply_fix"]:
        try:
            existing = gitignore.read_text(encoding="utf-8") if gitignore.is_file() else ""
            sep = "" if (not existing or existing.endswith("\n")) else "\n"
            gitignore.write_text(f"{existing}{sep}{entry}\n", encoding="utf-8", newline="\n")
            return _make_check(
                cid,
                severity="WARN",
                status="fixed",
                fixable=True,
                fixed=True,
                symptom=f"Appended {entry} to .gitignore.",
                root_cause="Local override config existed without a .gitignore entry.",
                evidence={"gitignore": str(gitignore), "hard_privacy_gitignore": _audit_hard_privacy_gitignore(repo_root)},
            )
        except OSError as exc:
            return _make_check(
                cid,
                severity="WARN",
                status="warn",
                fixable=True,
                symptom=f"Failed to update .gitignore: {exc}",
                evidence={"gitignore": str(gitignore), "hard_privacy_gitignore": hard_privacy},
                remediation=f"Add `{entry}` to .gitignore manually.",
            )

    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=True,
        symptom=".ops/fractalpus.local.json is not listed in .gitignore.",
        root_cause="Missing .gitignore entry risks committing local overrides.",
        evidence={"gitignore": str(gitignore), "hard_privacy_gitignore": hard_privacy},
        remediation="fractalpus doctor --fix --check config.local_gitignored",
    )


def _check_env_path_shim_shadow(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "env.path_shim_shadow"
    path_env = os.environ.get("PATH", "")
    candidates = ("fractalpus.exe", "fractalpus.cmd", "fractalpus.bat", "fractalpus") if os.name == "nt" else ("fractalpus",)
    found: list[str] = []
    seen: set[str] = set()
    for raw_dir in path_env.split(os.pathsep):
        if not raw_dir:
            continue
        d = Path(raw_dir)
        for name in candidates:
            p = d / name
            if p.is_file():
                key = str(p).lower() if sys.platform == "win32" else str(p)
                if key not in seen:
                    seen.add(key)
                    found.append(str(p))

    if len(found) > 1:
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=False,
            symptom=f"Multiple fractalpus executables found on PATH ({len(found)}).",
            root_cause="Shadowed PATH shim may invoke an outdated Fractalpus version.",
            evidence={"executables": found},
            remediation="Remove duplicate/stale fractalpus shims from PATH.",
        )

    return _make_check(
        cid,
        severity="WARN",
        status="ok",
        symptom="No PATH shim shadowing detected.",
        evidence={"executables": found},
    )


def _check_ops_state_files(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "ops.state_files"
    mission = _resolve_ops_dir(repo_root, filename="MISSION.json") / "MISSION.json"
    current = _resolve_ops_dir(repo_root, filename="CURRENT.md") / "CURRENT.md"
    missing: list[str] = []
    if not mission.is_file():
        missing.append(".ops/MISSION.json")
    if not current.is_file():
        missing.append(".ops/CURRENT.md")

    if not missing:
        return _make_check(cid, severity="WARN", status="ok", symptom=".ops/MISSION.json and .ops/CURRENT.md are present.")

    if ctx["apply_fix"]:
        created: list[str] = []
        ops_dir = _resolve_ops_dir(repo_root)
        ops_dir.mkdir(parents=True, exist_ok=True)
        if not mission.is_file():
            tpl = dict(_MISSION_TEMPLATE)
            tpl["updated_at"] = _utc_now().isoformat().replace("+00:00", "Z")
            _atomic_write_json(ops_dir / "MISSION.json", tpl)
            created.append(".ops/MISSION.json")
        if not current.is_file():
            (ops_dir / "CURRENT.md").write_text(_CURRENT_TEMPLATE, encoding="utf-8", newline="\n")
            created.append(".ops/CURRENT.md")
        return _make_check(
            cid,
            severity="WARN",
            status="fixed",
            fixable=True,
            fixed=True,
            symptom=f"Scaffolded missing state file(s): {', '.join(created)}.",
            root_cause="Required .ops state files were absent.",
            evidence={"created": created},
        )

    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=True,
        symptom=f"Missing .ops state file(s): {', '.join(missing)}.",
        root_cause="Repository .ops state directory is not initialized.",
        evidence={"missing": missing},
        remediation="fractalpus doctor --fix --check ops.state_files",
    )


def _check_smartscripts_integrity(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "smartscripts.integrity"
    ss_dir = _resolve_ops_dir(repo_root) / "smartscripts"
    if not ss_dir.is_dir():
        return _make_check(cid, severity="ERROR", status="ok", symptom="No .ops/smartscripts directory present.")

    drifted: list[str] = []
    degraded: list[str] = []
    checked = 0
    for manifest in sorted(ss_dir.glob("*/v1.manifest.json")):
        checked += 1
        data, err = _read_json(manifest)
        if err or not isinstance(data, dict):
            drifted.append(f"{manifest.parent.name}:invalid_manifest")
            continue
        if data.get("degraded") is True:
            degraded.append(manifest.parent.name)
        expected = data.get("sha256") or data.get("script_sha256")
        script_path = manifest.parent / "v1_script.py"
        if isinstance(expected, str) and expected.strip():
            if not script_path.is_file():
                drifted.append(f"{manifest.parent.name}:missing_script")
            else:
                expected_low = expected.strip().lower()
                if (
                    _sha256_file(script_path).lower() != expected_low
                    and _sha256_text_lf(script_path).lower() != expected_low
                    and _sha256_text_crlf(script_path).lower() != expected_low
                ):
                    drifted.append(f"{manifest.parent.name}:sha256_mismatch")

    if drifted or degraded:
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            fixable=False,
            symptom=f"SmartScript integrity failure: drifted={drifted}, degraded={degraded}",
            root_cause="Manifest SHA-256 mismatch or degraded flag set.",
            evidence={"checked": checked, "drifted": drifted, "degraded": degraded},
            remediation="Regenerate or restore the affected SmartScript manifest and script.",
        )

    return _make_check(
        cid,
        severity="ERROR",
        status="ok",
        symptom=f"Verified {checked} SmartScript manifest(s).",
        evidence={"checked": checked},
    )


def _check_prereq_toolchains(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "prereq.toolchains"
    py_ok = sys.version_info >= (3, 10)
    git_bin = shutil.which("git")
    gh_bin = shutil.which("gh")
    ev = {
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "git": git_bin,
        "gh": gh_bin,
        "ghost_hands": audit_ghost_hands_readiness(repo_root),
    }
    if not py_ok or not git_bin:
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            fixable=False,
            symptom=f"Missing/outdated required toolchain (python>=3.10: {py_ok}, git: {bool(git_bin)}).",
            root_cause="Required runtime prerequisite is absent or too old.",
            evidence=ev,
            remediation="Install Python 3.10+ and git.",
        )
    if not gh_bin:
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=False,
            symptom="Optional GitHub CLI (`gh`) not found on PATH.",
            root_cause="gh is not installed or not on PATH.",
            evidence=ev,
            remediation="Install GitHub CLI (`gh`) for PR/board automation.",
        )
    return _make_check(
        cid,
        severity="INFO",
        status="ok",
        symptom="All required and optional toolchains detected (python, git, gh).",
        evidence=ev,
    )


def _check_organ_runtime_activation(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "organ.runtime_activation"
    _ = ctx
    root_cfg_exists = (repo_root / "fractalpus.config.json").is_file()
    ops_cfg_path = repo_root / ".ops" / "fractalpus.json"
    ops_cfg_exists = ops_cfg_path.is_file()
    if not root_cfg_exists and not ops_cfg_exists:
        return _make_check(
            cid,
            severity="INFO",
            status="ok",
            symptom="Organ runtime activation audit skipped (uninitialized repository).",
            evidence={"available": True, "skipped": True, "reason": "not_applicable"},
        )
    ops_local_cfg_path = repo_root / ".ops" / "fractalpus.local.json"
    ops_cfg: dict[str, Any] | None = None
    for cfg_path in (ops_cfg_path, ops_local_cfg_path):
        if not cfg_path.is_file():
            continue
        try:
            parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return _make_check(
                cid,
                severity="INFO",
                status="ok",
                symptom="Organ runtime activation audit skipped (invalid JSON in .ops config).",
                evidence={"available": True, "skipped": True, "reason": "invalid_config_json"},
            )
        if not isinstance(parsed, dict):
            return _make_check(
                cid,
                severity="INFO",
                status="ok",
                symptom="Organ runtime activation audit skipped (invalid JSON in .ops config).",
                evidence={"available": True, "skipped": True, "reason": "invalid_config_json"},
            )
        if cfg_path == ops_cfg_path:
            ops_cfg = parsed
    if isinstance(ops_cfg, dict):
        oa_cfg = ops_cfg.get("organ_activation_audit")
        if oa_cfg is False or (
            isinstance(oa_cfg, dict)
            and (
                oa_cfg.get("enabled") is False
                or oa_cfg.get("retired") is True
                or str(oa_cfg.get("status") or "").strip().lower() in {"disabled", "retired"}
            )
        ):
            return _make_check(
                cid,
                severity="INFO",
                status="ok",
                symptom="Organ runtime activation audit skipped (disabled in config).",
                evidence={"available": True, "skipped": True, "reason": "disabled_in_config"},
            )
    try:
        from fractalpus import organ_activation_audit  # type: ignore[import-not-found]
    except ImportError as exc:
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=False,
            symptom="Organ runtime activation audit module is unavailable.",
            root_cause=f"ImportError loading fractalpus.organ_activation_audit: {exc}",
            evidence={"available": False, "error": str(exc)},
            remediation="Ensure fractalpus/organ_activation_audit.py is installed and importable.",
        )

    try:
        report = organ_activation_audit.run_organ_activation_audit(
            repo_root=repo_root,
            include_downstream_init=False,
        )
    except Exception as exc:
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=False,
            symptom=f"Organ runtime activation audit raised {type(exc).__name__}: {exc}",
            root_cause="Unexpected exception while auditing organ runtime activation.",
            evidence={"available": True, "error": f"{type(exc).__name__}: {exc}"},
            remediation="Inspect fractalpus.organ_activation_audit for runtime errors.",
        )

    if not isinstance(report, dict):
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=False,
            symptom="Organ runtime activation audit returned a non-dict report.",
            root_cause="Unexpected return type from run_organ_activation_audit.",
            evidence={"available": True, "type": type(report).__name__},
            remediation="Ensure run_organ_activation_audit returns the documented report dict.",
        )

    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    failing_verdicts = getattr(
        organ_activation_audit,
        "FAILING_VERDICTS",
        frozenset({"SHADOW_ONLY", "FLAG_GATED", "BYPASSED", "HALF_WIRED"}),
    )
    failing_organs: list[str] = [
        str(oid) for oid in (report.get("failing_organs") or []) if oid
    ]
    organs = report.get("organs") if isinstance(report.get("organs"), list) else []
    for org in organs:
        if isinstance(org, dict) and org.get("verdict") in failing_verdicts:
            oid = str(org.get("id") or "")
            if oid and oid not in failing_organs:
                failing_organs.append(oid)

    dormant_count = int(summary.get("dormant", 0) or 0)
    dormant_organs = [
        str(org.get("id"))
        for org in organs
        if isinstance(org, dict) and org.get("verdict") == "DORMANT" and org.get("id")
    ]
    evidence = {
        "available": True,
        "ok": report.get("ok"),
        "summary": summary,
        "failing_organs": failing_organs,
        "dormant_organs": dormant_organs,
        "elapsed_ms": report.get("elapsed_ms"),
    }

    if failing_organs or not report.get("ok", False):
        failing_label = ", ".join(failing_organs) if failing_organs else "unknown"
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            fixable=False,
            symptom=f"Core organ runtime activation failure: {failing_label}",
            root_cause="One or more core organs are SHADOW_ONLY, FLAG_GATED, BYPASSED, or HALF_WIRED.",
            evidence=evidence,
            remediation="Run `python -m fractalpus.organ_activation_audit` for per-organ details and remediations.",
        )

    if dormant_count > 0 or dormant_organs:
        dormant_label = ", ".join(dormant_organs) if dormant_organs else f"{dormant_count} organ(s)"
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=False,
            symptom=f"Core organ(s) active in config but dormant (zero recent receipts): {dormant_label}",
            root_cause="One or more active organs have no L4 ops receipts yet.",
            evidence=evidence,
            remediation="Run `python -m fractalpus.organ_activation_audit --strict-live` to inspect dormant organs.",
        )

    return _make_check(
        cid,
        severity="INFO",
        status="ok",
        symptom=f"All {summary.get('total', len(organs))} core organ(s) passed runtime activation checks.",
        evidence=evidence,
    )


_CHECK_REGISTRY = {
    "lock.upgrade_stale": _check_lock_upgrade_stale,
    "lock.pip_debris": _check_lock_pip_debris,
    "lease.ops_expired": _check_lease_ops_expired,
    "lease.heterarchy_audit": _check_lease_heterarchy_audit,
    "parity.release_semver": _check_parity_release_semver,
    "parity.live_runtime_plugin": _check_parity_live_runtime_plugin,
    "parity.plugin_root_order": _check_parity_plugin_root_order,
    "parity.ops_lock_json": _check_parity_ops_lock_json,
    "parity.split_brain": _check_parity_split_brain,
    "plugin.legacy_conflicts": _check_plugin_legacy_conflicts,
    "hooks.registration": _check_hooks_registration,
    "hooks.hash_runtime": _check_hooks_hash_runtime,
    "shifts.orphaned_cards": _check_shifts_orphaned_cards,
    "worktree.stale_merged": _check_worktree_stale_merged,
    "train.hygiene": _check_train_hygiene,
    "config.schema_valid": _check_config_schema_valid,
    "config.banned_models": _check_config_banned_models,
    "config.local_gitignored": _check_config_local_gitignored,
    "env.path_shim_shadow": _check_env_path_shim_shadow,
    "ops.state_files": _check_ops_state_files,
    "smartscripts.integrity": _check_smartscripts_integrity,
    "prereq.toolchains": _check_prereq_toolchains,
    "organ.runtime_activation": _check_organ_runtime_activation,
}


def _compute_exit_code(
    checks: list[dict[str, Any]],
    *,
    fix: bool,
    yes: bool,
    live_probes: dict[str, Any] | None,
    strict: bool = False,
) -> int:
    has_error = any(c["status"] == "error" for c in checks)
    has_confirm = any(c["status"] == "confirm_required" for c in checks)
    has_warn = any(c["status"] == "warn" for c in checks)

    if live_probes is not None and not live_probes.get("ok", True):
        has_error = True

    if fix and not yes and has_confirm:
        return 3
    if has_error:
        return 2
    if has_confirm:
        return 3
    if has_warn and strict:
        return 1
    return 0


def run_doctor(
    repo_root: Path | str | None = None,
    *,
    fix: bool = False,
    dry_run: bool = False,
    yes: bool = False,
    strict: bool = False,
    check: str | None = None,
    verify_live: bool = False,
    plugins_dir: Path | str | None = None,
    verbose: bool = False,
    native_bin: Path | str | None = None,
    mcp_status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run Fractalpus diagnostic checks and return a structured report dict."""
    t0 = time.perf_counter()
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    plug_dir = Path(plugins_dir) if plugins_dir is not None else None
    mode = "fix" if fix else "check"
    apply_fix = bool(fix and not dry_run)

    if check is not None and check not in _CHECK_REGISTRY:
        return {
            "schema_version": SCHEMA_VERSION,
            "command": COMMAND_NAME,
            "mode": mode,
            "dry_run": bool(dry_run),
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "exit_code": 2,
            "summary": {"ok": 0, "warn": 0, "error": 1, "confirm_required": 0, "fixed": 0},
            "checks": [
                _make_check(
                    check,
                    severity="ERROR",
                    status="error",
                    symptom=f"Unknown check ID: {check!r}",
                    root_cause="Check ID is not registered in CHECK_IDS.",
                    evidence={"valid_checks": list(CHECK_IDS)},
                    remediation="Run `fractalpus doctor --json` to list all valid check IDs.",
                )
            ],
        }

    selected_ids = (check,) if check is not None else CHECK_IDS
    ctx = {
        "apply_fix": apply_fix,
        "yes": bool(yes),
        "plugins_dir": plug_dir,
        "verbose": bool(verbose),
        "native_bin": native_bin,
        "mcp_status": mcp_status,
    }

    run_cache: dict[str, Any] = {}
    token = _RUN_CACHE.set(run_cache)

    def _run_one(cid: str) -> dict[str, Any]:
        ct0 = time.perf_counter()
        t_tok = _RUN_CACHE.set(run_cache)
        try:
            result = _CHECK_REGISTRY[cid](root, ctx)
        finally:
            _RUN_CACHE.reset(t_tok)
        result["duration_ms"] = round((time.perf_counter() - ct0) * 1000.0, 3)
        return result

    try:
        if not apply_fix and len(selected_ids) > 1:
            max_workers = max(1, min(len(selected_ids), max(1, (os.cpu_count() or 4) * 2)))
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                checks = list(pool.map(_run_one, selected_ids))
        else:
            checks = [_run_one(cid) for cid in selected_ids]
    finally:
        _RUN_CACHE.reset(token)

    live_probes_result: dict[str, Any] | None = None
    if verify_live:
        try:
            from fractalpus import live_probes as _lp  # type: ignore[import-not-found]

            live_probes_result = _lp.run_live_probes(repo_root=root)
            if not isinstance(live_probes_result, dict):
                live_probes_result = {"ok": bool(live_probes_result), "result": live_probes_result}
        except ImportError:
            live_probes_result = {
                "ok": False,
                "available": False,
                "error": "fractalpus.live_probes module is not installed",
            }
        except Exception as exc:
            live_probes_result = {"ok": False, "available": True, "error": str(exc)}

    summary = {"ok": 0, "warn": 0, "error": 0, "confirm_required": 0, "fixed": 0}
    for c in checks:
        st = c["status"]
        if st in summary:
            summary[st] += 1

    exit_code = _compute_exit_code(
        checks, fix=fix, yes=yes, live_probes=live_probes_result, strict=strict
    )
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "command": COMMAND_NAME,
        "ok": exit_code == 0,
        "mode": mode,
        "dry_run": bool(dry_run),
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        "exit_code": exit_code,
        "summary": summary,
        "checks": checks,
    }
    if verify_live:
        report["live_probes"] = live_probes_result
    for c in checks:
        if c.get("id") == "parity.split_brain" and isinstance(c.get("evidence"), dict):
            report["parity_receipt"] = c["evidence"]
            break
    return report


def _marker(status: str) -> str:
    return {
        "ok": "[OK]",
        "warn": "[WARN]",
        "error": "[ERR]",
        "fixed": "[FIX]",
        "confirm_required": "[CONFIRM]",
    }.get(status, "[INFO]")


def _use_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    return bool(getattr(sys.stdout, "isatty", lambda: False)())


def _colorize(text: str, status: str, enabled: bool) -> str:
    if not enabled:
        return text
    codes = {"ok": "32", "fixed": "36", "warn": "33", "confirm_required": "35", "error": "31"}
    code = codes.get(status)
    return f"\033[{code}m{text}\033[0m" if code else text


def format_human(report: dict[str, Any], *, verbose: bool = False) -> str:
    """Format a doctor report dict for human readers."""
    color = _use_color()
    mode = report.get("mode", "check")
    header = f"Fractalpus Doctor ({mode}, dry-run)" if report.get("dry_run") else f"Fractalpus Doctor ({mode})"
    lines: list[str] = [header]
    for c in report.get("checks", []):
        st = str(c.get("status", "ok"))
        tag = _colorize(_marker(st), st, color)
        lines.append(f"{tag} {c['id']}: {c.get('symptom', '')}")
        if st != "ok" and c.get("remediation"):
            lines.append(f"  Fix: {c['remediation']}")
        elif verbose and c.get("root_cause"):
            lines.append(f"  Cause: {c['root_cause']}")
        if verbose:
            ev = c.get("evidence") if isinstance(c.get("evidence"), dict) else {}
            cid = c.get("id")
            if cid == "config.schema_valid" and isinstance(ev.get("topology_parallelism"), dict):
                tp = ev["topology_parallelism"]
                lines.append(f"  Topology Parallelism: {tp['summary']}")
            elif cid == "prereq.toolchains" and isinstance(ev.get("ghost_hands"), dict):
                gh = ev["ghost_hands"]
                lines.append(
                    f"  Ghost Hands: ready={gh['ready']} binaries_available={gh['binaries_available']} headless_ci_safe={gh['headless_ci_safe']}"
                )
            elif cid == "lease.heterarchy_audit" and isinstance(ev.get("crlf_receipts"), dict):
                cr = ev["crlf_receipts"]
                if cr.get("crlf_files"):
                    lines.append(
                        f"  CRLF Receipts: detected={len(cr['crlf_files'])} normalized={len(cr.get('normalized_files', []))}"
                    )

    s = report.get("summary", {})
    lines.append(
        "Summary: "
        f"ok={s.get('ok', 0)} warn={s.get('warn', 0)} error={s.get('error', 0)} "
        f"confirm={s.get('confirm_required', 0)} fixed={s.get('fixed', 0)} "
        f"(exit={report.get('exit_code', 0)}, {report.get('duration_ms', 0.0):.1f}ms)"
    )
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus doctor", description="Fractalpus health diagnostics.")
    parser.add_argument("--fix", action="store_true", help="Apply safe, non-destructive repairs.")
    parser.add_argument("--dry-run", action="store_true", help="Preview actions without writing to disk.")
    parser.add_argument("--yes", action="store_true", help="Confirm destructive repairs.")
    parser.add_argument("--strict", action="store_true", help="Treat warnings as non-zero exit (exit=1).")
    parser.add_argument("--check", default=None, help="Run a single check ID.")
    parser.add_argument("--verify-live", action="store_true", help="Run optional live probes.")
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    parser.add_argument("--verbose", action="store_true", help="Include additional diagnostic details.")
    parser.add_argument("--repo", default=None, help="Repository root path (default: cwd).")
    parser.add_argument("--plugins-dir", default=None, help="Optional plugins/site-packages directory.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    report = run_doctor(
        args.repo,
        fix=args.fix,
        dry_run=args.dry_run,
        yes=args.yes,
        strict=args.strict,
        check=args.check,
        verify_live=args.verify_live,
        plugins_dir=args.plugins_dir,
        verbose=args.verbose,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_human(report, verbose=args.verbose))
    return int(report["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
