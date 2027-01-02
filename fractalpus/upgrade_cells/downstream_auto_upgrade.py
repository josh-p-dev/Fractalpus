"""Opt-in downstream auto-upgrade policy, ETag release check, and execution engine.

Allows downstream repositories consuming Fractalpus releases to opt into
automatic background upgrades (default ``enabled: false``) with:
- Repo-over-user config resolution (``.ops/fractalpus.json`` > ``~/.config/fractalpus/config.json`` > ``~/.fractalpus/config.json``)
- HTTP ``ETag`` caching honoring ``check_interval_minutes``
- Semver major-version guard (``allow_major: false`` by default)
- Cross-process lockfile (``auto_upgrade.lock``) with stale-PID recovery
- Self-repo skip (source checkouts of ``josh-p-dev/Fractalpus`` use ``local_self_upgrade``)
- Delegation to ``fractalpus upgrade --from-github --ref <tag> --json``
- Structured JSON receipt recording canary & rollback status
- Zero edits to tracked repo files (never dirties ``git status``)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile  # noqa: F401  # retained for test monkeypatch compatibility
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json as _fs_atomic_write_json
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.upgrade_cells.post_upgrade_parity_gate import (
    run_post_upgrade_parity_gate,
)

DEFAULT_GITHUB_REPO = "josh-p-dev/Fractalpus"
DEFAULT_PYTHON_PROBE_TIMEOUT: float = 5.0
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ZERO_SHA256_HEX = "0" * 64
_STUB_VERSION_TOKEN_RE = re.compile(r"(?:^|[-_])0\.0\.0(?:[-_.]|$)")
STATE_FILENAME = "auto_upgrade_state.json"
ACK_FILENAME = "auto_upgrade_ack.json"
LOCK_FILENAME = "auto_upgrade.lock"

DEFAULT_AUTO_UPGRADE_CONFIG: dict[str, Any] = {
    "enabled": False,
    "channel": "latest",
    "check_interval_minutes": 15,
    "allow_major": False,
    "verify_canary": True,
    "rollback_on_failure": True,
    "notify_on_upgrade": True,
    "defer_on_active_shifts": True,
    "python_probe_timeout": DEFAULT_PYTHON_PROBE_TIMEOUT,
}

_SEMVER_RE = re.compile(
    r"^[vV]?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def default_user_state_dir() -> Path:
    return Path.home() / ".fractalpus"


def default_user_config_path() -> Path:
    return default_user_state_dir() / "config.json"


def default_xdg_config_path() -> Path:
    return Path.home() / ".config" / "fractalpus" / "config.json"


def default_repos_registry_path() -> Path:
    return Path.home() / ".config" / "fractalpus" / "repos.json"


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_json_dict_strict(path: Path) -> dict[str, Any]:
    """Read JSON object strictly: absent file -> ``{}``, malformed/non-object -> raise ``ValueError``."""
    if not path.exists():
        return {}
    if not path.is_file():
        raise ValueError(f"Config path is not a regular file: {path}")
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError(f"Unable to read config file {path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"Malformed JSON in config file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Config file must contain a JSON object: {path}")  # noqa: TRY004
    return data


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write *data* as strictly BOM-less UTF-8 JSON."""
    _fs_atomic_write_json(path, data, indent=2, sort_keys=False)


def _normalize_config(raw: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(DEFAULT_AUTO_UPGRADE_CONFIG)
    if "enabled" in raw:
        # Strict JSON boolean only: "false", 1, etc. fail closed to False.
        cfg["enabled"] = raw["enabled"] if isinstance(raw["enabled"], bool) else False
    if isinstance(raw.get("channel"), str) and raw["channel"].strip():
        ch = raw["channel"].strip().lower()
        if ch in ("latest", "stable", "main", "local-main"):
            cfg["channel"] = ch
    if "check_interval_minutes" in raw:
        try:
            if not isinstance(raw["check_interval_minutes"], bool):
                interval = int(raw["check_interval_minutes"])
                cfg["check_interval_minutes"] = max(1, interval)
        except (TypeError, ValueError):
            pass
    if "allow_major" in raw:
        cfg["allow_major"] = raw["allow_major"] if isinstance(raw["allow_major"], bool) else False
    for key in ("verify_canary", "rollback_on_failure", "notify_on_upgrade"):
        if key in raw and isinstance(raw[key], bool):
            cfg[key] = raw[key]
    if "defer_on_active_shifts" in raw:
        cfg["defer_on_active_shifts"] = (
            raw["defer_on_active_shifts"]
            if isinstance(raw["defer_on_active_shifts"], bool)
            else DEFAULT_AUTO_UPGRADE_CONFIG["defer_on_active_shifts"]
        )
    if "python_probe_timeout" in raw and not isinstance(raw["python_probe_timeout"], bool):
        try:
            probe_t = float(raw["python_probe_timeout"])
            if probe_t > 0:
                cfg["python_probe_timeout"] = probe_t
        except (TypeError, ValueError):
            pass
    return cfg


def resolve_auto_upgrade_config(
    repo_root: Path | str | None = None,
    *,
    user_config_path: Path | None = None,
) -> dict[str, Any]:
    """Merge default -> legacy ``~/.fractalpus/config.json`` -> canonical ``~/.config/fractalpus/config.json`` -> repo ``.ops/fractalpus.json``.

    When *user_config_path* is explicitly provided, only that file is used for the
    user layer so callers and tests retain deterministic override behavior.
    """
    merged: dict[str, Any] = dict(DEFAULT_AUTO_UPGRADE_CONFIG)
    if user_config_path is not None:
        user_data = _read_json_dict(Path(user_config_path))
        if isinstance(user_data.get("auto_upgrade"), dict):
            merged.update(user_data["auto_upgrade"])
    else:
        for u_path in (default_user_config_path(), default_xdg_config_path()):
            user_data = _read_json_dict(u_path)
            if isinstance(user_data.get("auto_upgrade"), dict):
                merged.update(user_data["auto_upgrade"])

    if repo_root is not None:
        r_path = Path(repo_root) / ".ops" / "fractalpus.json"
        repo_data = _read_json_dict(r_path)
        if isinstance(repo_data.get("auto_upgrade"), dict):
            merged.update(repo_data["auto_upgrade"])

    return _normalize_config(merged)


def _is_ephemeral_temp_fp_dir(raw_path: Path | str | None) -> bool:
    """Return True if *raw_path* points to an ephemeral ``<tempdir>/fp_*`` directory."""
    if not raw_path:
        return False
    try:
        candidate = Path(raw_path).resolve()
        temp_root = Path(tempfile.gettempdir()).resolve()
        rel = candidate.relative_to(temp_root)
    except (OSError, ValueError):
        return False
    return bool(rel.parts) and rel.parts[0].startswith("fp_")


def prune_stale_repos_registry(
    repos_path: Path | str | None = None,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Atomically prune dead/non-existent or ephemeral ``Temp/fp_*`` entries from ``repos.json``.

    Missing or malformed registry files are handled safely without raising or
    mutating disk state. Live non-ephemeral entries are preserved untouched.
    """
    target = Path(repos_path) if repos_path is not None else default_repos_registry_path()
    if not target.is_file():
        return {
            "ok": True,
            "path": str(target),
            "dry_run": bool(dry_run),
            "pruned": 0,
            "kept": 0,
            "removed_paths": [],
            "reason": "missing_file",
        }
    try:
        data = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return {
            "ok": False,
            "path": str(target),
            "dry_run": bool(dry_run),
            "pruned": 0,
            "kept": 0,
            "removed_paths": [],
            "reason": "malformed_json",
        }
    if not isinstance(data, dict) or not isinstance(data.get("repos"), list):
        return {
            "ok": False,
            "path": str(target),
            "dry_run": bool(dry_run),
            "pruned": 0,
            "kept": 0,
            "removed_paths": [],
            "reason": "invalid_schema",
        }

    kept: list[Any] = []
    removed_paths: list[str] = []
    for entry in data["repos"]:
        raw_path = entry.get("path") if isinstance(entry, dict) else None
        if (
            isinstance(raw_path, str)
            and raw_path.strip()
            and not _is_ephemeral_temp_fp_dir(raw_path)
            and Path(raw_path).exists()
        ):
            kept.append(entry)
        else:
            removed_paths.append(str(raw_path or ""))

    if removed_paths and not dry_run:
        updated = dict(data)
        updated["repos"] = kept
        _atomic_write_json(target, updated)

    return {
        "ok": True,
        "path": str(target),
        "dry_run": bool(dry_run),
        "pruned": len(removed_paths),
        "kept": len(kept),
        "removed_paths": removed_paths,
        "reason": "pruned" if removed_paths else "clean",
    }


def is_auto_upgrade_enabled(
    repo_root: Path | str | None = None,
    *,
    user_config_path: Path | None = None,
) -> bool:
    """Return True iff opt-in downstream auto-upgrade is explicitly enabled."""
    return bool(
        resolve_auto_upgrade_config(repo_root, user_config_path=user_config_path).get("enabled")
    )


def save_auto_upgrade_config(
    *,
    enabled: bool,
    repo_root: Path | str | None = None,
    is_global: bool = False,
    interval_minutes: int | None = None,
    allow_major: bool | None = None,
    channel: str | None = None,
    defer_on_active_shifts: bool | None = None,
    user_config_path: Path | None = None,
) -> dict[str, Any]:
    """Persist ``auto_upgrade`` settings to repo ``.ops/fractalpus.json`` or user config."""
    if is_global:
        target = Path(user_config_path) if user_config_path is not None else default_user_config_path()
    else:
        root = Path(repo_root).expanduser().resolve() if repo_root is not None else Path.cwd().resolve()
        target = root / ".ops" / "fractalpus.json"

    data = _read_json_dict_strict(target)
    section = dict(DEFAULT_AUTO_UPGRADE_CONFIG)
    if isinstance(data.get("auto_upgrade"), dict):
        section.update(data["auto_upgrade"])
    section["enabled"] = bool(enabled) if isinstance(enabled, bool) else False
    if interval_minutes is not None:
        section["check_interval_minutes"] = max(1, int(interval_minutes))
    if allow_major is not None:
        section["allow_major"] = bool(allow_major) if isinstance(allow_major, bool) else False
    if channel is not None and channel.strip().lower() in ("latest", "stable", "main", "local-main"):
        section["channel"] = channel.strip().lower()
    if defer_on_active_shifts is not None:
        section["defer_on_active_shifts"] = (
            defer_on_active_shifts if isinstance(defer_on_active_shifts, bool) else False
        )
    data["auto_upgrade"] = _normalize_config(section)
    _atomic_write_json(target, data)
    return {"ok": True, "path": str(target), "auto_upgrade": data["auto_upgrade"]}


def parse_semver(raw: Any) -> tuple[int, int, int, tuple[str, ...]] | None:
    """Parse SemVer 2.0.0 with optional leading ``v``/``V`` prefix."""
    if not isinstance(raw, str):
        return None
    match = _SEMVER_RE.match(raw.strip())
    if match is None:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    pre_raw = match.group(4)
    prerelease = tuple(pre_raw.split(".")) if pre_raw is not None else ()
    return (major, minor, patch, prerelease)


def compare_semver(
    a: tuple[int, int, int, tuple[str, ...]],
    b: tuple[int, int, int, tuple[str, ...]],
) -> int:
    """Compare two parsed SemVer tuples; return -1, 0, or 1."""
    core_a, core_b = (a[0], a[1], a[2]), (b[0], b[1], b[2])
    if core_a < core_b:
        return -1
    if core_a > core_b:
        return 1
    pre_a, pre_b = a[3], b[3]
    if not pre_a and not pre_b:
        return 0
    if not pre_a:
        return 1
    if not pre_b:
        return -1
    for id_a, id_b in zip(pre_a, pre_b):
        if id_a == id_b:
            continue
        a_num = id_a.isascii() and id_a.isdigit()
        b_num = id_b.isascii() and id_b.isdigit()
        if a_num and b_num:
            return -1 if int(id_a) < int(id_b) else 1
        if a_num != b_num:
            return -1 if a_num else 1
        return -1 if id_a < id_b else 1
    if len(pre_a) < len(pre_b):
        return -1
    if len(pre_a) > len(pre_b):
        return 1
    return 0


def is_eligible_upgrade(
    installed_version: str,
    candidate_version: str,
    *,
    allow_major: bool = False,
) -> tuple[bool, str]:
    """Return ``(eligible, reason)`` enforcing monotonic and major-version guards."""
    inst = parse_semver(installed_version)
    cand = parse_semver(candidate_version)
    if inst is None:
        return False, f"invalid_installed_version:{installed_version}"
    if cand is None:
        return False, f"invalid_candidate_version:{candidate_version}"
    if compare_semver(cand, inst) <= 0:
        return False, "up_to_date"
    if cand[0] > inst[0] and not allow_major:
        return False, f"major_upgrade_blocked:{inst[0]}->{cand[0]}"
    return True, "eligible"


def is_self_repo(repo_root: Path | str | None) -> bool:
    """Return True if *repo_root* is the ``josh-p-dev/Fractalpus`` source checkout."""
    if repo_root is None:
        return False
    root = Path(repo_root)
    if not (root / "fractalpus" / "local_self_upgrade.py").is_file():
        return False
    if not (root / "plugin.json").is_file():
        return False
    git_entry = root / ".git"
    git_config: Path | None = None
    if git_entry.is_dir():
        git_config = git_entry / "config"
    elif git_entry.is_file():
        try:
            text = git_entry.read_text(encoding="utf-8", errors="replace").strip()
            if text.lower().startswith("gitdir:"):
                gitdir_raw = text.split(":", 1)[1].strip()
                gitdir = Path(gitdir_raw)
                if not gitdir.is_absolute():
                    gitdir = (root / gitdir).resolve()
                commondir_file = gitdir / "commondir"
                if commondir_file.is_file():
                    cd_raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                    cd_path = Path(cd_raw)
                    if not cd_path.is_absolute():
                        cd_path = (gitdir / cd_path).resolve()
                    git_config = cd_path / "config"
                else:
                    git_config = gitdir / "config"
        except OSError:
            git_config = None
    if git_config is not None and git_config.is_file():
        try:
            cfg_text = git_config.read_text(encoding="utf-8", errors="replace").lower()
            if "josh-p-dev/fractalpus" in cfg_text:
                return True
        except OSError:
            pass
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            py_text = pyproject.read_text(encoding="utf-8", errors="replace")
            if re.search(r'(?m)^name\s*=\s*"fractalpus"\s*$', py_text):
                return True
        except OSError:
            pass
    return False


def get_installed_version() -> str:
    candidates: list[str] = []
    try:
        import fractalpus

        ver = str(getattr(fractalpus, "__version__", "") or "").strip().lstrip("vV")
        if ver and ver != "0.0.0":
            candidates.append(ver)
    except Exception:  # noqa: BLE001, S110
        pass
    try:
        plugin_json = Path.home() / ".gemini" / "config" / "plugins" / "fractalpus" / "plugin.json"
        if plugin_json.is_file():
            data = json.loads(plugin_json.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                ver = str(data.get("version") or "").strip().lstrip("vV")
                if ver and ver != "0.0.0":
                    candidates.append(ver)
    except Exception:  # noqa: BLE001, S110
        pass
    try:
        import importlib.metadata

        ver = str(importlib.metadata.version("fractalpus") or "").strip().lstrip("vV")
        if ver and ver != "0.0.0":
            candidates.append(ver)
    except Exception:  # noqa: BLE001, S110
        pass
    if not candidates:
        return "0.0.0"
    best_ver = ""
    best_sv = None
    for cand in candidates:
        sv = parse_semver(cand)
        if sv is None:
            continue
        if best_sv is None or compare_semver(sv, best_sv) > 0:
            best_sv = sv
            best_ver = cand
    return best_ver if best_ver else candidates[0]


def resolve_state_dir(
    repo_root: Path | str | None = None,
    *,
    is_global: bool = False,
    state_dir: Path | None = None,
) -> Path:
    if state_dir is not None:
        return Path(state_dir)
    if not is_global and repo_root is not None:
        ops_dir = Path(repo_root) / ".ops"
        if ops_dir.is_dir():
            return ops_dir
    return default_user_state_dir()


def resolve_state_path(
    repo_root: Path | str | None = None,
    *,
    is_global: bool = False,
    state_dir: Path | None = None,
) -> Path:
    return resolve_state_dir(repo_root, is_global=is_global, state_dir=state_dir) / STATE_FILENAME


def resolve_lock_path(
    repo_root: Path | str | None = None,
    *,
    is_global: bool = False,
    state_dir: Path | None = None,
) -> Path:
    return resolve_state_dir(repo_root, is_global=is_global, state_dir=state_dir) / LOCK_FILENAME


def read_state(state_path: Path) -> dict[str, Any]:
    return _read_json_dict(state_path)


def write_state(state_path: Path, state: dict[str, Any]) -> None:
    _atomic_write_json(state_path, state)


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == 259  # STILL_ACTIVE
                return True
            finally:
                kernel32.CloseHandle(handle)
        except OSError:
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


def is_lock_held(lock_path: Path, *, stale_after_sec: float = 600.0) -> bool:
    if not lock_path.is_file():
        return False
    try:
        info = json.loads(lock_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        info = {}
    created_ts = float(info.get("created_ts") or 0.0) if isinstance(info, dict) else 0.0
    if created_ts and (time.time() - created_ts) > stale_after_sec:
        return False
    pid = int(info.get("pid") or 0) if isinstance(info, dict) else 0
    if pid > 0:
        return _pid_is_alive(pid)
    try:
        return (time.time() - lock_path.stat().st_mtime) <= stale_after_sec
    except OSError:
        return False


@contextmanager
def acquire_lock(lock_path: Path, *, stale_after_sec: float = 600.0) -> Iterator[bool]:
    """Acquire an exclusive cross-process lockfile; yields ``True`` if acquired."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    acquired = False
    for _attempt in range(2):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if is_lock_held(lock_path, stale_after_sec=stale_after_sec):
                break
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                break
            continue
        except OSError:
            break
        try:
            payload = json.dumps({"pid": os.getpid(), "created_ts": time.time()})
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
        except OSError:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass
            break
        acquired = True
        break

    try:
        yield acquired
    finally:
        if acquired:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def _normalize_sha256_hex(raw: str) -> str:
    """Return lowercase 64-char hex digest if valid, else empty string."""
    val = str(raw or "").strip()
    if val.lower().startswith("sha256:"):
        val = val[7:].strip()
    return val.lower() if _SHA256_HEX_RE.match(val) else ""


def _verify_wheel_file_sha256(wheel_path: Path, expected_sha256: str) -> tuple[bool, str]:
    """Stream-hash *wheel_path* and compare against *expected_sha256* before extraction."""
    expected = _normalize_sha256_hex(expected_sha256)
    if not expected:
        return False, "invalid_expected_sha256"
    if not wheel_path.is_file():
        return False, f"staged_path_missing:{wheel_path}"
    hasher = hashlib.sha256()
    try:
        with wheel_path.open("rb") as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
    except OSError as exc:
        return False, f"wheel_read_error:{exc}"
    actual = hasher.hexdigest().lower()
    if not hmac.compare_digest(actual, expected):
        return False, f"sha256_mismatch:{wheel_path.name}"
    return True, actual


def _is_checksum_manifest_name(name: str) -> bool:
    lower = str(name or "").strip().lower()
    return (
        lower in ("sha256sums.txt", "checksums.txt", "sha384sums", "sha384sums.txt")
        or lower.endswith("-sha256sums.txt")
    )


def _normalize_manifest_filename(raw_name: str) -> str:
    cleaned = str(raw_name or "").strip().lstrip("*").replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if "/" in cleaned:
        cleaned = cleaned.rsplit("/", 1)[-1]
    return cleaned


def _compute_file_sha256(path: Path) -> tuple[bool, str]:
    """Stream-hash *path* returning ``(ok, hex_digest_or_error)``."""
    if not path.is_file():
        return False, f"file_missing:{path}"
    hasher = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
    except OSError as exc:
        return False, f"file_read_error:{exc}"
    return True, hasher.hexdigest().lower()


def is_git_tracked_file(repo_root: Path | str, target_path: Path | str) -> bool:
    """Return True if *target_path* is tracked in git under *repo_root*."""
    root = Path(repo_root).expanduser().resolve()
    target = Path(target_path).expanduser().resolve()
    try:
        rel = target.relative_to(root)
    except ValueError:
        return False
    if not (root / ".git").exists():
        return False
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--error-unmatch", "--", str(rel).replace("\\", "/")],
            capture_output=True,
            text=True,
            timeout=5.0,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def guard_untracked_write_path(repo_root: Path | str | None, target_path: Path | str) -> tuple[bool, str]:
    """Fail-closed guard forbidding auto-upgrade mutations to git-tracked repo files."""
    if repo_root is None:
        return True, ""
    if is_git_tracked_file(repo_root, target_path):
        return False, f"git_tracked_file_mutation_forbidden:{target_path}"
    return True, ""


def sync_native_binary_verified(
    src_path: Path | str,
    dst_path: Path | str,
    *,
    expected_sha256: str | None = None,
    require_executable: bool = True,
) -> dict[str, Any]:
    """Atomically copy a native binary and verify size, SHA-256, and executable integrity post-write."""
    src = Path(src_path).expanduser()
    dst = Path(dst_path).expanduser()
    if not src.is_file():
        return {"ok": False, "verified": False, "error": f"src_missing:{src}"}
    try:
        src_size = src.stat().st_size
    except OSError as exc:
        return {"ok": False, "verified": False, "error": f"src_stat_error:{exc}"}
    if src_size <= 0:
        return {"ok": False, "verified": False, "error": f"src_empty:{src}"}

    src_ok, src_sha = _compute_file_sha256(src)
    if not src_ok:
        return {"ok": False, "verified": False, "error": src_sha}

    if expected_sha256 is not None:
        norm_expected = _normalize_sha256_hex(expected_sha256)
        if not norm_expected:
            return {"ok": False, "verified": False, "error": "invalid_expected_sha256"}
        if not hmac.compare_digest(src_sha, norm_expected):
            return {"ok": False, "verified": False, "error": f"src_sha256_mismatch:{src.name}"}

    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=str(dst.parent))
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as out_fh, src.open("rb") as in_fh:
            while True:
                chunk = in_fh.read(1024 * 1024)
                if not chunk:
                    break
                out_fh.write(chunk)
            out_fh.flush()
            try:
                os.fsync(out_fh.fileno())
            except OSError:
                pass
        if require_executable and os.name != "nt":
            cur_mode = tmp_path.stat().st_mode
            tmp_path.chmod(cur_mode | 0o111)
        os.replace(tmp_path, dst)
        tmp_path = None
    except OSError as exc:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return {"ok": False, "verified": False, "error": f"write_failed:{exc}"}

    # Verify-after-write integrity check from disk.
    try:
        dst_size = dst.stat().st_size
    except OSError as exc:
        return {"ok": False, "verified": False, "error": f"post_write_stat_error:{exc}"}
    if dst_size != src_size:
        return {
            "ok": False,
            "verified": False,
            "error": f"post_write_size_mismatch:{dst_size}!={src_size}",
        }
    dst_ok, dst_sha = _compute_file_sha256(dst)
    if not dst_ok:
        return {"ok": False, "verified": False, "error": f"post_write_{dst_sha}"}
    if not hmac.compare_digest(dst_sha, src_sha):
        return {"ok": False, "verified": False, "error": f"post_write_sha256_mismatch:{dst.name}"}
    if require_executable and os.name != "nt" and not os.access(dst, os.X_OK):
        return {"ok": False, "verified": False, "error": f"post_write_not_executable:{dst.name}"}

    return {
        "ok": True,
        "verified": True,
        "src": str(src),
        "dst": str(dst),
        "size_bytes": dst_size,
        "sha256": dst_sha,
    }


def discover_path_pythons(
    *,
    python_probe_timeout: float = DEFAULT_PYTHON_PROBE_TIMEOUT,
    env_path: str | None = None,
    include_current: bool = True,
) -> list[dict[str, Any]]:
    """Discover Python interpreters across the full ``PATH`` using a distinct probe timeout."""
    timeout_s = max(0.1, float(python_probe_timeout))
    raw_path = env_path if env_path is not None else os.environ.get("PATH", "")
    candidate_names: tuple[str, ...] = (
        ("python.exe", "python3.exe")
        if os.name == "nt"
        else ("python3", "python")
    )
    candidates: list[Path] = []
    if include_current and sys.executable:
        candidates.append(Path(sys.executable))
    for entry in raw_path.split(os.pathsep):
        cleaned = entry.strip().strip('"')
        if not cleaned:
            continue
        pdir = Path(cleaned)
        if not pdir.is_dir():
            continue
        for name in candidate_names:
            cand = pdir / name
            if cand.is_file():
                candidates.append(cand)
        if os.name != "nt":
            try:
                for child in sorted(pdir.iterdir()):
                    if child.is_file() and re.match(r"^python3\.\d+$", child.name):
                        candidates.append(child)
            except OSError:
                continue

    results: list[dict[str, Any]] = []
    seen_resolved: set[str] = set()
    probe_code = (
        "import sys; "
        "print(sys.executable); "
        "print('.'.join(str(x) for x in sys.version_info[:3]))"
    )
    kwargs = windows_silent_subprocess_kwargs()
    for cand in candidates:
        try:
            resolved_key = os.path.normcase(os.path.normpath(str(cand.resolve())))
        except OSError:
            resolved_key = os.path.normcase(os.path.normpath(str(cand)))
        if resolved_key in seen_resolved:
            continue
        seen_resolved.add(resolved_key)
        try:
            proc = subprocess.run(
                [str(cand), "-I", "-B", "-c", probe_code],
                capture_output=True,
                text=True,
                timeout=timeout_s,
                shell=False,
                check=False,
                **kwargs,
            )
        except (OSError, subprocess.TimeoutExpired, subprocess.SubprocessError):
            continue
        if proc.returncode != 0:
            continue
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        exe_out, ver_out = lines[0], lines[1]
        if not ver_out or ver_out == "0.0.0":
            continue
        results.append(
            {
                "path": str(cand),
                "resolved_path": exe_out,
                "version": ver_out,
                "ok": True,
            }
        )
    return results


def _parse_checksum_manifest(text: str, wheel_name: str) -> tuple[str, str]:
    """Parse SHA256SUMS/SHA384SUMS manifest for *wheel_name*.

    Returns ``(digest_hex, error)``. Fails closed on duplicate/conflicting entries
    and rejects ``0.0.0`` stub manifests or all-zero digests.
    """
    target = _normalize_manifest_filename(wheel_name).lower()
    if not target:
        return "", "missing_wheel_name"
    if _STUB_VERSION_TOKEN_RE.search(target):
        return "", f"stub_0_0_0_manifest:{wheel_name}"
    found: str | None = None
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest_raw, fname_raw = parts[0].strip().lower(), parts[1].strip()
        fname = _normalize_manifest_filename(fname_raw).lower()
        if _STUB_VERSION_TOKEN_RE.search(fname):
            return "", f"stub_0_0_0_manifest:{fname}"
        if digest_raw == _ZERO_SHA256_HEX:
            return "", f"stub_zero_digest_manifest:{fname}"
        if fname != target:
            continue
        if not _SHA256_HEX_RE.match(digest_raw):
            continue
        if found is None:
            found = digest_raw
        elif not hmac.compare_digest(found, digest_raw):
            return "", f"conflicting_manifest_digest:{wheel_name}"
    if not found:
        return "", f"wheel_not_in_manifest:{wheel_name}"
    return found, ""


def _release_has_sha256_asset(body: dict[str, Any]) -> bool:
    """Return True iff release JSON advertises a wheel with a valid 64-hex SHA-256 digest or checksum manifest."""
    assets = body.get("assets")
    if not isinstance(assets, list):
        return False
    has_wheel = False
    has_sums = False
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip().lower()
        digest = str(asset.get("digest") or "").strip()
        if name.endswith(".whl"):
            has_wheel = True
            if digest.lower().startswith("sha256:") and _SHA256_HEX_RE.match(digest[7:].strip()):
                return True
        if _is_checksum_manifest_name(name):
            has_sums = True
    return has_wheel and has_sums


def _fetch_checksum_manifest_text(url: str, *, timeout: float = 10.0) -> str:
    """Fetch raw text of a release SHA256SUMS/checksums manifest URL."""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "fractalpus-auto-upgrade"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_latest_github_release(
    *,
    github_repo: str = DEFAULT_GITHUB_REPO,
    api_base_url: str = "https://api.github.com",
    etag: str = "",
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Query GitHub latest release API using HTTP ``ETag`` to avoid rate limits."""
    base = str(api_base_url or "https://api.github.com").rstrip("/")
    url = f"{base}/repos/{github_repo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "fractalpus-auto-upgrade",
    }
    if etag:
        headers["If-None-Match"] = etag
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            new_etag = str(resp.headers.get("ETag") or etag)
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            tag = str(body.get("tag_name") or "").strip() if isinstance(body, dict) else ""
            version = tag.lstrip("vV") if tag else ""
            wheel_sha256_verified = _release_has_sha256_asset(body) if isinstance(body, dict) else False
            raw_assets = body.get("assets") if isinstance(body, dict) and isinstance(body.get("assets"), list) else []
            wheel_name = ""
            wheel_url = ""
            wheel_sha256 = ""
            checksums_url = ""
            for asset in raw_assets:
                if not isinstance(asset, dict):
                    continue
                a_name = str(asset.get("name") or "").strip()
                a_lower = a_name.lower()
                a_url = str(asset.get("browser_download_url") or "").strip()
                if a_lower.endswith(".whl") and a_url:
                    a_sha = _normalize_sha256_hex(str(asset.get("digest") or ""))
                    if not wheel_url or (not wheel_sha256 and a_sha):
                        wheel_name = a_name
                        wheel_url = a_url
                        wheel_sha256 = a_sha
                if _is_checksum_manifest_name(a_lower) and not checksums_url:
                    checksums_url = a_url
            if wheel_name and not wheel_sha256 and checksums_url:
                try:
                    manifest_text = _fetch_checksum_manifest_text(checksums_url, timeout=timeout)
                    parsed_sha, _parse_err = _parse_checksum_manifest(manifest_text, wheel_name)
                    if parsed_sha:
                        wheel_sha256 = parsed_sha
                        wheel_sha256_verified = True
                    else:
                        wheel_sha256 = ""
                        wheel_sha256_verified = False
                except Exception:  # noqa: BLE001
                    wheel_sha256 = ""
                    wheel_sha256_verified = False
            elif not wheel_sha256:
                wheel_sha256_verified = False
            return {
                "ok": bool(tag),
                "status": status,
                "not_modified": False,
                "tag": tag,
                "version": version,
                "etag": new_etag if wheel_sha256_verified else "",
                "wheel_sha256_verified": wheel_sha256_verified,
                "wheel_name": wheel_name,
                "wheel_url": wheel_url,
                "wheel_sha256": wheel_sha256,
                "checksums_url": checksums_url,
                "assets": raw_assets,
                "error": "" if tag else "missing_tag_name",
            }
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return {
                "ok": True,
                "status": 304,
                "not_modified": True,
                "tag": "",
                "version": "",
                "etag": etag,
                "wheel_sha256_verified": False,
                "wheel_name": "",
                "wheel_url": "",
                "wheel_sha256": "",
                "checksums_url": "",
                "assets": [],
                "error": "",
            }
        return {
            "ok": False,
            "status": int(exc.code),
            "not_modified": False,
            "tag": "",
            "version": "",
            "etag": etag,
            "wheel_sha256_verified": False,
            "wheel_name": "",
            "wheel_url": "",
            "wheel_sha256": "",
            "checksums_url": "",
            "assets": [],
            "error": f"http_{exc.code}",
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "status": 0,
            "not_modified": False,
            "tag": "",
            "version": "",
            "etag": etag,
            "wheel_sha256_verified": False,
            "wheel_name": "",
            "wheel_url": "",
            "wheel_sha256": "",
            "checksums_url": "",
            "assets": [],
            "error": f"{type(exc).__name__}: {exc}",
        }


_CHECKSUM_MANIFEST_CANDIDATES: tuple[str, ...] = (
    "SHA256SUMS.txt",
    "sha256sums.txt",
    "checksums.txt",
    "SHA384SUMS.txt",
    "sha384sums.txt",
)


def _find_sibling_checksum_manifest(wheel_path: Path) -> Path | None:
    parent = wheel_path.parent
    if not parent.is_dir():
        return None
    for name in _CHECKSUM_MANIFEST_CANDIDATES:
        candidate = parent / name
        if candidate.is_file():
            return candidate
    try:
        for entry in sorted(parent.iterdir()):
            if entry.is_file() and _is_checksum_manifest_name(entry.name):
                return entry
    except OSError:
        return None
    return None


def _resolve_runner_wheel_verification(
    parsed: dict[str, Any],
    *,
    wheel_path: Path | str | None = None,
    expected_sha256: str | None = None,
    checksum_manifest_path: Path | str | None = None,
    checksum_manifest_text: str | None = None,
) -> tuple[bool, str, str, str]:
    """Verify wheel SHA-256 for ``_default_upgrade_runner`` with fail-closed semantics.

    Returns ``(verified, computed_sha256_hex, verified_wheel_path, error_reason)``.
    """
    raw_sha = _normalize_sha256_hex(str(parsed.get("wheel_sha256") or ""))
    raw_path = str(parsed.get("verified_wheel_path") or "").strip()
    raw_verified = parsed.get("wheel_sha256_verified") is True
    norm_expected = _normalize_sha256_hex(str(expected_sha256 or ""))

    if raw_verified and raw_sha and raw_path:
        if norm_expected and not hmac.compare_digest(raw_sha, norm_expected):
            return False, "", "", "sha256_mismatch:receipt_vs_expected"
        return True, raw_sha, raw_path, ""

    candidate_wheel: Path | None = None
    for raw_candidate in (
        wheel_path,
        raw_path or None,
        str(parsed.get("wheel_path") or "").strip() or None,
    ):
        if raw_candidate:
            p = Path(raw_candidate).expanduser()
            if p.is_file() and p.suffix.lower() == ".whl":
                candidate_wheel = p
                break
    if candidate_wheel is None:
        pkg_spec = str(parsed.get("package_spec") or "").strip()
        if pkg_spec.lower().endswith(".whl"):
            p = Path(pkg_spec).expanduser()
            if p.is_file():
                candidate_wheel = p
    if candidate_wheel is None:
        return False, "", "", "missing_verified_wheel_path"

    manifest_sha = ""
    manifest_text: str | None = checksum_manifest_text
    if manifest_text is None:
        manifest_file: Path | None = None
        if checksum_manifest_path is not None:
            mp = Path(checksum_manifest_path).expanduser()
            if mp.is_file():
                manifest_file = mp
            else:
                return False, "", "", f"missing_checksum_manifest:{mp.name}"
        else:
            manifest_file = _find_sibling_checksum_manifest(candidate_wheel)
        if manifest_file is not None:
            try:
                manifest_text = manifest_file.read_text(encoding="utf-8-sig")
            except OSError as exc:
                return False, "", "", f"checksum_manifest_read_error:{exc}"

    if manifest_text is not None:
        manifest_sha, manifest_err = _parse_checksum_manifest(manifest_text, candidate_wheel.name)
        if manifest_err:
            return False, "", "", manifest_err

    if manifest_sha and norm_expected and not hmac.compare_digest(manifest_sha, norm_expected):
        return False, "", "", "sha256_mismatch:manifest_vs_expected"

    digest_to_verify = manifest_sha or norm_expected
    if not digest_to_verify:
        return False, "", "", "missing_checksum_manifest"

    sha_ok, sha_detail = _verify_wheel_file_sha256(candidate_wheel, digest_to_verify)
    if not sha_ok:
        return False, "", "", sha_detail

    return True, sha_detail, str(candidate_wheel), ""


def _default_upgrade_runner(
    target_ref: str,
    *,
    repo_root: Path | None = None,
    timeout: float = 180.0,
    wheel_path: Path | str | None = None,
    expected_sha256: str | None = None,
    checksum_manifest_path: Path | str | None = None,
    checksum_manifest_text: str | None = None,
) -> dict[str, Any]:
    cmd = [
        sys.executable,
        "-I",
        "-B",
        "-m",
        "fractalpus",
        "upgrade",
        "--from-github",
        "--ref",
        target_ref,
        "--auto-upgrade",
        "--json",
    ]
    if repo_root is not None:
        cmd.extend(["--repo", str(repo_root)])
    kwargs = windows_silent_subprocess_kwargs()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root) if repo_root is not None else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
            **kwargs,
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "returncode": -1,
            "changed": False,
            "installed_version": "",
            "canary_ok": None,
            "canary_checks": [],
            "rolled_back": False,
            "rollback_ok": False,
            "rollback_reason": "",
            "rollback_error": "",
            "backup_preserved_path": "",
            "wheel_sha256": "",
            "verified_wheel_path": "",
            "wheel_sha256_verified": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
    parsed: dict[str, Any] = {}
    out = (proc.stdout or "").strip()
    if out:
        try:
            obj = json.loads(out)
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            pass
    if not parsed:
        return {
            "ok": False,
            "returncode": int(proc.returncode),
            "changed": False,
            "installed_version": "",
            "canary_ok": None,
            "canary_checks": [],
            "rolled_back": False,
            "rollback_ok": False,
            "rollback_reason": "",
            "rollback_error": "",
            "backup_preserved_path": "",
            "wheel_sha256": "",
            "verified_wheel_path": "",
            "wheel_sha256_verified": False,
            "error": (proc.stderr or "missing_upgrade_receipt").strip()[:500],
        }
    ok = proc.returncode == 0 and parsed.get("ok") is True
    changed = parsed.get("changed") is True
    raw_canary = parsed.get("canary_ok")
    canary_ok: bool | None = raw_canary if isinstance(raw_canary, bool) else None
    raw_checks = parsed.get("canary_checks")
    canary_checks: list[Any] = list(raw_checks or []) if isinstance(raw_checks, list) else []
    rolled_back = parsed.get("rolled_back") is True
    rollback_ok = parsed.get("rollback_ok") is True
    rollback_reason = str(parsed.get("rollback_reason") or "")
    rollback_error = str(parsed.get("rollback_error") or "")
    backup_preserved_path = str(parsed.get("backup_preserved_path") or "")
    wheel_sha256 = _normalize_sha256_hex(str(parsed.get("wheel_sha256") or ""))
    verified_wheel_path = str(parsed.get("verified_wheel_path") or "").strip()
    wheel_verified = parsed.get("wheel_sha256_verified") is True
    actual_ver = str(
        parsed.get("installed_version")
        or parsed.get("to_version")
        or parsed.get("new_version")
        or ""
    ).strip().lstrip("vV")
    err = str(parsed.get("error") or "") if not ok else ""
    if ok:
        wheel_verified, wheel_sha256, verified_wheel_path, verify_err = (
            _resolve_runner_wheel_verification(
                parsed,
                wheel_path=wheel_path,
                expected_sha256=expected_sha256,
                checksum_manifest_path=checksum_manifest_path,
                checksum_manifest_text=checksum_manifest_text,
            )
        )
        if not wheel_verified:
            ok = False
            err = verify_err or "wheel_sha256_unverified"
    else:
        wheel_verified = False
    if not ok and not err:
        err = (proc.stderr or f"exit_{proc.returncode}").strip()[:500]
    return {
        "ok": ok,
        "returncode": int(proc.returncode),
        "changed": changed,
        "installed_version": actual_ver,
        "canary_ok": canary_ok,
        "canary_checks": canary_checks,
        "rolled_back": rolled_back,
        "rollback_ok": rollback_ok,
        "rollback_reason": rollback_reason,
        "rollback_error": rollback_error,
        "backup_preserved_path": backup_preserved_path,
        "wheel_sha256": wheel_sha256,
        "verified_wheel_path": verified_wheel_path,
        "wheel_sha256_verified": wheel_verified,
        "error": err,
        "raw": parsed,
    }


def _base_receipt(
    *,
    now: datetime,
    interval_minutes: int,
    installed_version: str,
    prev_state: dict[str, Any],
) -> dict[str, Any]:
    return {
        "last_check_utc": _format_utc(now),
        "installed_version": installed_version,
        "latest_version": str(prev_state.get("latest_version") or installed_version),
        "latest_tag": str(prev_state.get("latest_tag") or ""),
        "etag": str(prev_state.get("etag") or ""),
        "upgraded_from": str(prev_state.get("upgraded_from") or ""),
        "upgraded_to": str(prev_state.get("upgraded_to") or ""),
        "last_notified_version": str(prev_state.get("last_notified_version") or ""),
        "canary_ok": prev_state.get("canary_ok"),
        "rolled_back": bool(prev_state.get("rolled_back", False)),
        "error": "",
        "next_check_utc": _format_utc(now + timedelta(minutes=interval_minutes)),
        "status": "unknown",
        "skipped_reason": "",
    }


_INACTIVE_SHIFT_STATUSES: frozenset[str] = frozenset(
    {"retired", "archived", "completed", "done", "closed", "failed"}
)


def count_active_shifts(
    repo_root: Path | str | None = None,
    *,
    shifts_dirs: Sequence[Path | str] | None = None,
    filter_stale: bool = False,
    stale_after_sec: float = 1800.0,
) -> tuple[int, list[str]]:
    """Count active bus shift cards across repo ``.ops/shifts`` and configured shift dirs."""
    candidate_dirs: list[Path] = []
    seen_dirs: set[str] = set()

    def _add_dir(raw: Path | str | None) -> None:
        if raw is None:
            return
        p = Path(raw).expanduser()
        key = os.path.normcase(os.path.normpath(str(p)))
        if key not in seen_dirs:
            seen_dirs.add(key)
            candidate_dirs.append(p)

    if repo_root is not None:
        root = Path(repo_root).expanduser()
        _add_dir(root / ".ops" / "shifts")
        repo_cfg = _read_json_dict(root / ".ops" / "fractalpus.json")
        paths_cfg = repo_cfg.get("paths")
        if isinstance(paths_cfg, dict) and isinstance(paths_cfg.get("shifts_dir"), str) and paths_cfg["shifts_dir"].strip():
            _add_dir(paths_cfg["shifts_dir"].strip())
        elif isinstance(repo_cfg.get("shifts_dir"), str) and repo_cfg["shifts_dir"].strip():
            _add_dir(repo_cfg["shifts_dir"].strip())

    if shifts_dirs is not None:
        for sd in shifts_dirs:
            _add_dir(sd)
    elif repo_root is None:
        _add_dir(default_user_state_dir() / "shifts")

    active_ids: list[str] = []
    seen_ids: set[str] = set()
    now_ts = time.time()
    for sdir in candidate_dirs:
        if not sdir.is_dir():
            continue
        try:
            entries = sorted(sdir.glob("*.json"))
        except OSError:
            continue
        for card_path in entries:
            if card_path.name.lower().endswith(".staleness.json"):
                continue
            card = _read_json_dict(card_path)
            if not card:
                continue
            status = str(card.get("status") or "").strip().lower()
            if status in _INACTIVE_SHIFT_STATUSES:
                continue
            if (
                bool(card.get("retired"))
                or bool(card.get("archived"))
                or bool(card.get("done"))
                or card.get("active") is False
            ):
                continue
            if filter_stale:
                raw_pid = card.get("pid") if card.get("pid") is not None else card.get("process_id")
                has_live_pid = False
                if raw_pid is not None and not isinstance(raw_pid, bool):
                    try:
                        pid_val = int(raw_pid)
                    except (TypeError, ValueError):
                        pid_val = 0
                    if pid_val > 0:
                        if not _pid_is_alive(pid_val):
                            continue
                        has_live_pid = True
                card_ts: float | None = None
                for ts_key in ("updated_utc", "updated_at", "last_heartbeat_utc", "created_at", "started_at"):
                    parsed_dt = _parse_utc(card.get(ts_key))
                    if parsed_dt is not None:
                        card_ts = parsed_dt.timestamp()
                        break
                if card_ts is None:
                    try:
                        card_ts = card_path.stat().st_mtime
                    except OSError:
                        card_ts = None
                is_fresh = card_ts is not None and (now_ts - card_ts) <= stale_after_sec
                if not is_fresh:
                    continue
                if not has_live_pid and not is_fresh:
                    continue
            shift_id = str(
                card.get("cid")
                or card.get("conversation_id")
                or card.get("slot")
                or ""
            ).strip()
            if not shift_id:
                if not any(k in card for k in ("level", "role", "status")):
                    continue
                shift_id = card_path.stem
            if shift_id not in seen_ids:
                seen_ids.add(shift_id)
                active_ids.append(shift_id)
    return len(active_ids), active_ids


def sync_ops_lockfile_version(
    repo_root: Path | str,
    installed_version: str,
    *,
    create_if_missing: bool = False,
    previous_version: str | None = None,
    ref: str | None = None,
) -> dict[str, Any]:
    """Atomically sync ``.ops/fractalpus.lock.json`` ``installed_version`` when present."""
    root = Path(repo_root)
    lock_path = root / ".ops" / "fractalpus.lock.json"
    allowed, guard_err = guard_untracked_write_path(root, lock_path)
    if not allowed:
        return {
            "ok": False,
            "present": lock_path.is_file(),
            "updated": False,
            "skipped": True,
            "path": str(lock_path),
            "error": guard_err,
        }
    ver = str(installed_version or "").strip().lstrip("vV")
    norm_prev_arg = str(previous_version or "").strip().lstrip("vV") if previous_version else ""
    resolved_ref = str(ref).strip() if ref else (f"v{ver}" if ver and ver != "0.0.0" else "")
    if not ver or ver == "0.0.0":
        resolved = get_installed_version()
        if resolved and resolved != "0.0.0":
            ver = resolved
    if not lock_path.is_file():
        if not create_if_missing:
            return {
                "ok": True,
                "present": False,
                "updated": False,
                "path": str(lock_path),
                "installed_version": ver,
                "version": ver,
                "plugin_version": ver,
            }
        if not ver or ver == "0.0.0":
            return {
                "ok": False,
                "present": False,
                "updated": False,
                "path": str(lock_path),
                "error": "empty_or_unknown_installed_version",
            }
        stamp = _format_utc(_utc_now())
        payload: dict[str, Any] = {
            "installed_version": ver,
            "version": ver,
            "plugin_version": ver,
            "updated_utc": stamp,
            "updated_at": stamp,
        }
        if norm_prev_arg:
            payload["previous_version"] = norm_prev_arg
        if resolved_ref:
            payload["ref"] = resolved_ref
        try:
            _atomic_write_json(lock_path, payload)
        except OSError as exc:
            return {
                "ok": False,
                "present": False,
                "updated": False,
                "path": str(lock_path),
                "error": f"{type(exc).__name__}: {exc}",
            }
        return {
            "ok": True,
            "present": True,
            "created": True,
            "updated": True,
            "path": str(lock_path),
            "old_version": norm_prev_arg or None,
            "previous_version": norm_prev_arg or None,
            "ref": resolved_ref or None,
            "installed_version": ver,
            "version": ver,
            "plugin_version": ver,
            "updated_utc": stamp,
        }
    if not ver or ver == "0.0.0":
        return {
            "ok": False,
            "present": True,
            "updated": False,
            "path": str(lock_path),
            "error": "empty_or_unknown_installed_version",
        }
    try:
        data = _read_json_dict_strict(lock_path)
    except ValueError as exc:
        return {
            "ok": False,
            "present": True,
            "updated": False,
            "path": str(lock_path),
            "error": str(exc),
        }
    old_ver = data.get("installed_version")
    norm_old = str(old_ver or "").strip().lstrip("vV")
    version_ok = ("version" not in data) or (
        str(data.get("version") or "").strip().lstrip("vV") == ver
    )
    plugin_version_ok = ("plugin_version" not in data) or (
        str(data.get("plugin_version") or "").strip().lstrip("vV") == ver
    )
    fractalpus_version_ok = ("fractalpus_version" not in data) or (
        str(data.get("fractalpus_version") or "").strip().lstrip("vV") == ver
    )
    if norm_old == ver and version_ok and plugin_version_ok and fractalpus_version_ok:
        return {
            "ok": True,
            "present": True,
            "updated": False,
            "path": str(lock_path),
            "installed_version": ver,
            "version": ver,
            "plugin_version": ver,
        }
    stamp = _format_utc(_utc_now())
    eff_prev = norm_prev_arg or (norm_old if norm_old and norm_old != ver else "")
    data["installed_version"] = ver
    data["version"] = ver
    data["plugin_version"] = ver
    if eff_prev:
        data["previous_version"] = eff_prev
    if resolved_ref:
        data["ref"] = resolved_ref
    if "fractalpus_version" in data:
        data["fractalpus_version"] = ver
    data["updated_utc"] = stamp
    data["updated_at"] = stamp
    try:
        _atomic_write_json(lock_path, data)
    except OSError as exc:
        return {
            "ok": False,
            "present": True,
            "updated": False,
            "path": str(lock_path),
            "error": f"{type(exc).__name__}: {exc}",
        }
    return {
        "ok": True,
        "present": True,
        "updated": True,
        "path": str(lock_path),
        "old_version": old_ver,
        "previous_version": eff_prev or None,
        "ref": resolved_ref or None,
        "installed_version": ver,
        "version": ver,
        "plugin_version": ver,
        "updated_utc": stamp,
    }


def sync_upgrade_state_and_lockfile(
    repo_root: Path | str,
    installed_version: str,
    *,
    previous_version: str | None = None,
    ref: str | None = None,
    state_path: Path | None = None,
    canary_ok: bool | None = None,
) -> dict[str, Any]:
    """Atomically update both legacy ``~/.fractalpus/auto_upgrade_state.json`` and ``.ops/fractalpus.lock.json`` (plus repo ``.ops/auto_upgrade_state.json`` when present)."""
    ver = str(installed_version or "").strip().lstrip("vV")
    norm_prev = str(previous_version or "").strip().lstrip("vV") if previous_version else ""
    resolved_ref = str(ref).strip() if ref else (f"v{ver}" if ver else "")
    lock_res = sync_ops_lockfile_version(
        repo_root,
        ver,
        create_if_missing=True,
        previous_version=norm_prev or None,
        ref=resolved_ref or None,
    )
    target_state = (
        Path(state_path)
        if state_path is not None
        else default_user_state_dir() / STATE_FILENAME
    )
    existing_state = _read_json_dict(target_state)
    updated_state = dict(existing_state)
    updated_state.update(
        {
            "installed_version": ver,
            "version": ver,
            "previous_version": norm_prev or lock_res.get("previous_version") or "",
            "ref": resolved_ref,
            "updated_utc": _format_utc(_utc_now()),
        }
    )
    if canary_ok is not None:
        updated_state["canary_ok"] = bool(canary_ok)
    write_state(target_state, updated_state)
    repo_state_path: str | None = None
    repo_ops_dir = Path(repo_root) / ".ops"
    if repo_ops_dir.is_dir():
        repo_state = repo_ops_dir / STATE_FILENAME
        if repo_state.resolve() != target_state.resolve():
            repo_existing = _read_json_dict(repo_state)
            repo_updated = dict(repo_existing)
            repo_updated.update(
                {
                    "installed_version": ver,
                    "version": ver,
                    "previous_version": norm_prev or lock_res.get("previous_version") or "",
                    "ref": resolved_ref,
                    "updated_utc": updated_state["updated_utc"],
                }
            )
            if canary_ok is not None:
                repo_updated["canary_ok"] = bool(canary_ok)
            write_state(repo_state, repo_updated)
            repo_state_path = str(repo_state)
        else:
            repo_state_path = str(repo_state)
    return {
        "ok": bool(lock_res.get("ok")),
        "state_path": str(target_state),
        "repo_state_path": repo_state_path,
        "lockfile_sync": lock_res,
        "state": updated_state,
    }


def verify_post_upgrade_parity_gate(
    package_root: Path | str | None = None,
    *,
    package_name: str = "fractalpus",
    subpackages: Sequence[str] | None = None,
    python_executables: Sequence[str] | None = None,
    sys_path_entries: Sequence[Path | str] | None = None,
    manifest: Path | str | dict[str, str] | None = None,
    artifact_root: Path | str | None = None,
    enforce_manifest: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Run the post-upgrade parity gate, defaulting *package_root* to the live ``fractalpus`` package."""
    resolved_root = (
        Path(package_root)
        if package_root is not None
        else Path(__file__).resolve().parents[1]
    )
    return run_post_upgrade_parity_gate(
        resolved_root,
        package_name=package_name,
        subpackages=subpackages,
        python_executables=python_executables,
        sys_path_entries=sys_path_entries,
        manifest=manifest,
        artifact_root=artifact_root,
        enforce_manifest=enforce_manifest,
        timeout=timeout,
    )


def verify_live_install_health(
    python_executable: str | None = None,
    timeout: float = 15.0,
    *,
    check_parity_gate: bool = False,
    parity_manifest_path: Path | str | None = None,
    parity_package_root: Path | str | None = None,
    parity_package_name: str = "fractalpus",
) -> dict[str, Any]:
    """Verify the live install can import ``fractalpus._paths`` and run ``--version``."""
    py = python_executable or sys.executable
    kwargs = windows_silent_subprocess_kwargs()
    import_code = (
        "import fractalpus, fractalpus._paths; "
        "print(getattr(fractalpus, '__version__', ''))"
    )
    try:
        imp_proc = subprocess.run(
            [py, "-I", "-B", "-c", import_code],
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
            **kwargs,
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "import_ok": False,
            "cli_ok": False,
            "version": "",
            "error": f"import_probe_failed:{type(exc).__name__}: {exc}",
        }
    if imp_proc.returncode != 0:
        err = (imp_proc.stderr or imp_proc.stdout or f"exit_{imp_proc.returncode}").strip()[:500]
        return {
            "ok": False,
            "import_ok": False,
            "cli_ok": False,
            "version": "",
            "error": f"import_probe_failed:{err}",
        }
    imp_ver = (
        (imp_proc.stdout or "").strip().splitlines()[-1].strip()
        if (imp_proc.stdout or "").strip()
        else ""
    )
    try:
        cli_proc = subprocess.run(
            [py, "-m", "fractalpus", "--version"],
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
            **kwargs,
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "import_ok": True,
            "cli_ok": False,
            "version": imp_ver,
            "error": f"cli_probe_failed:{type(exc).__name__}: {exc}",
        }
    if cli_proc.returncode != 0:
        err = (cli_proc.stderr or cli_proc.stdout or f"exit_{cli_proc.returncode}").strip()[:500]
        return {
            "ok": False,
            "import_ok": True,
            "cli_ok": False,
            "version": imp_ver,
            "error": f"cli_probe_failed:{err}",
        }
    result: dict[str, Any] = {
        "ok": True,
        "import_ok": True,
        "cli_ok": True,
        "version": imp_ver,
        "error": "",
    }
    if check_parity_gate or parity_manifest_path is not None:
        parity_res = verify_post_upgrade_parity_gate(
            parity_package_root,
            package_name=parity_package_name,
            python_executables=[py],
            manifest=parity_manifest_path,
            enforce_manifest=parity_manifest_path is not None,
            timeout=timeout,
        )
        result["parity_gate"] = parity_res
        if not parity_res.get("passed"):
            codes = ",".join(str(c) for c in (parity_res.get("violation_codes") or []))
            result["ok"] = False
            result["error"] = f"post_upgrade_parity_gate_failed:{codes}"
    return result


def verify_staged_wheel_canary(
    stage_or_wheel: Path | str,
    *,
    expected_sha256: str | None = None,
    require_sha256: bool = False,
    python_executable: str | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Run an isolated pre-swap canary import against a staged directory or ``.whl`` file.

    When *expected_sha256* is supplied (or *require_sha256* is True), verifies
    the wheel's SHA-256 digest BEFORE any extraction or import (B1-06).
    """
    target = Path(stage_or_wheel).expanduser()
    if not target.exists():
        return {
            "ok": False,
            "canary_ok": False,
            "version": "",
            "error": f"staged_path_missing:{target}",
        }
    if target.is_file() and target.suffix.lower() == ".whl" and (expected_sha256 is not None or require_sha256):
        sha_ok, sha_detail = _verify_wheel_file_sha256(target, expected_sha256 or "")
        if not sha_ok:
            return {
                "ok": False,
                "canary_ok": False,
                "sha256_mismatch": True,
                "version": "",
                "error": sha_detail,
            }
    py = python_executable or sys.executable
    canary_code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "import fractalpus, fractalpus._paths; "
        "print(getattr(fractalpus, '__version__', ''))"
    )
    def _run_probe(stage_dir: Path) -> dict[str, Any]:
        try:
            proc = subprocess.run(
                [py, "-I", "-B", "-c", canary_code, str(stage_dir)],
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=False,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "canary_ok": False,
                "version": "",
                "error": f"{type(exc).__name__}: {exc}",
            }
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit_{proc.returncode}").strip()[:500]
            return {
                "ok": False,
                "canary_ok": False,
                "version": "",
                "error": err,
            }
        ver = (proc.stdout or "").strip().splitlines()[-1].strip() if (proc.stdout or "").strip() else ""
        return {
            "ok": True,
            "canary_ok": True,
            "version": ver,
            "error": "",
        }

    if target.is_file() and target.suffix.lower() == ".whl":
        try:
            from fractalpus.upgrade_cells.canary_rollback import safe_extract_zip

            with tempfile.TemporaryDirectory(prefix="fractalpus_canary_") as tmp_dir:
                safe_extract_zip(target, tmp_dir)
                return _run_probe(Path(tmp_dir))
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "canary_ok": False,
                "version": "",
                "error": f"wheel_extract_failed:{type(exc).__name__}: {exc}",
            }
    if target.is_dir():
        return _run_probe(target)
    return {
        "ok": False,
        "canary_ok": False,
        "version": "",
        "error": f"unsupported_stage_target:{target}",
    }


def reconcile_timed_out_tx(
    repo_root: Path | str,
    *,
    tx_timeout_seconds: float = 180.0,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Reconcile a stale/pending ``.ops/auto_upgrade_tx.json`` left behind by a timeout."""
    root = Path(repo_root)
    tx_path = root / ".ops" / "auto_upgrade_tx.json"
    if not tx_path.is_file():
        return {"ok": True, "reconciled": False, "reason": "no_tx_file", "path": str(tx_path)}
    tx_data = _read_json_dict(tx_path)
    status = str(tx_data.get("status") or "").strip().lower()
    if status != "pending":
        return {
            "ok": True,
            "reconciled": False,
            "reason": f"status_{status or 'unknown'}",
            "path": str(tx_path),
            "status": status,
        }
    cur_now = now or _utc_now()
    ts_raw = tx_data.get("updated_utc") or tx_data.get("started_utc") or tx_data.get("created_utc")
    ts_dt = _parse_utc(ts_raw)
    if ts_dt is None:
        try:
            ts_dt = datetime.fromtimestamp(tx_path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            ts_dt = None
    age_s = (cur_now - ts_dt).total_seconds() if ts_dt is not None else tx_timeout_seconds + 1.0
    if age_s < float(tx_timeout_seconds):
        return {
            "ok": True,
            "reconciled": False,
            "reason": "tx_still_fresh",
            "age_seconds": round(max(0.0, age_s), 2),
            "path": str(tx_path),
        }
    reconciled = dict(tx_data)
    reconciled["previous_status"] = status
    reconciled["status"] = "timed_out_reconciled"
    reconciled["reconciled_utc"] = _format_utc(cur_now)
    reconciled["reconciled_reason"] = f"pending_tx_exceeded_{int(tx_timeout_seconds)}s"
    reconciled["age_seconds"] = round(max(0.0, age_s), 2)
    try:
        _atomic_write_json(tx_path, reconciled)
    except OSError as exc:
        return {"ok": False, "reconciled": False, "error": f"{type(exc).__name__}: {exc}", "path": str(tx_path)}
    return {
        "ok": True,
        "reconciled": True,
        "reason": reconciled["reconciled_reason"],
        "age_seconds": reconciled["age_seconds"],
        "path": str(tx_path),
        "status": "timed_out_reconciled",
    }


def run_downstream_auto_upgrade(
    repo_root: Path | str | None = None,
    *,
    force: bool = False,
    force_while_active: bool = False,
    dry_run: bool = False,
    quiet: bool = False,
    user_config_path: Path | None = None,
    state_dir: Path | None = None,
    user_state_path: Path | None = None,
    shifts_dirs: Sequence[Path | str] | None = None,
    github_repo: str = DEFAULT_GITHUB_REPO,
    installed_version: str | None = None,
    fetch_fn: Callable[..., dict[str, Any]] | None = None,
    upgrade_runner: Callable[..., dict[str, Any]] | None = None,
    pre_swap_canary: Callable[[], dict[str, Any]] | None = None,
    staged_wheel_path: Path | str | None = None,
    expected_wheel_sha256: str | None = None,
    parity_manifest_path: Path | str | None = None,
    check_parity_gate: bool = False,
    check_depot_drift: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Execute one fail-closed downstream opt-in auto-upgrade check/apply cycle."""
    del quiet  # reserved for callers matching CLI flag signature
    root = Path(repo_root).expanduser().resolve() if repo_root is not None else None
    cfg = resolve_auto_upgrade_config(root, user_config_path=user_config_path)
    cur_now = now or _utc_now()
    interval = int(cfg["check_interval_minutes"])
    inst_ver = (installed_version or get_installed_version()).strip().lstrip("vV")

    state_path = resolve_state_path(root, state_dir=state_dir)
    lock_path = resolve_lock_path(root, state_dir=state_dir)
    prev_state = read_state(state_path)
    receipt = _base_receipt(
        now=cur_now,
        interval_minutes=interval,
        installed_version=inst_ver,
        prev_state=prev_state,
    )

    if not cfg["enabled"] and not force:
        receipt["status"] = "skipped"
        receipt["skipped_reason"] = "disabled"
        return receipt

    if root is not None and (root / ".ops" / "auto_upgrade_tx.json").is_file():
        tx_rec = reconcile_timed_out_tx(root, now=cur_now)
        if tx_rec.get("reconciled"):
            receipt["tx_reconciled"] = tx_rec

    if is_self_repo(root):
        receipt["status"] = "skipped"
        receipt["skipped_reason"] = "self_repo"
        return receipt

    if root is not None and _is_ephemeral_temp_fp_dir(root):
        receipt["status"] = "skipped"
        receipt["skipped_reason"] = "ephemeral_temp_dir"
        return receipt

    if not dry_run:
        try:
            prune_res = prune_stale_repos_registry()
            if prune_res.get("pruned"):
                receipt["repos_registry_pruned"] = prune_res["pruned"]
        except OSError:
            pass

    if not force and cfg.get("defer_on_active_shifts") is True:
        active_count, active_ids = count_active_shifts(
            root,
            shifts_dirs=shifts_dirs,
            filter_stale=True,
        )
        if active_count > 0:
            if not force_while_active:
                receipt["ok"] = True
                receipt["action"] = "deferred_active_shifts"
                receipt["status"] = "deferred_active_shifts"
                receipt["skipped_reason"] = "active_shifts"
                receipt["active_shifts"] = active_count
                receipt["active_shift_ids"] = active_ids
                receipt["reason"] = f"Deferred auto-upgrade while {active_count} bus shift(s) are active"
                if not dry_run:
                    write_state(state_path, receipt)
                return receipt
            receipt["forced_while_active"] = True
            receipt["active_shifts"] = active_count
            receipt["active_shift_ids"] = active_ids

    def _write_dual_state(rec: dict[str, Any]) -> None:
        allowed, _err = guard_untracked_write_path(root, state_path)
        if allowed:
            write_state(state_path, rec)
        dual_target = (
            Path(user_state_path)
            if user_state_path is not None
            else (default_user_state_dir() / STATE_FILENAME if state_dir is None else None)
        )
        if dual_target is not None and dual_target.resolve() != state_path.resolve():
            dual_allowed, _dual_err = guard_untracked_write_path(root, dual_target)
            if dual_allowed:
                write_state(dual_target, rec)

    def _ensure_canary_if_needed(rec: dict[str, Any]) -> None:
        if cfg.get("verify_canary", True) and rec.get("canary_ok") is not True:
            health = verify_live_install_health()
            rec["canary_ok"] = bool(health.get("ok"))
            if not rec["canary_ok"] and health.get("error"):
                rec["canary_error"] = str(health["error"])

    with acquire_lock(lock_path) as acquired:
        if not acquired:
            receipt["status"] = "skipped"
            receipt["skipped_reason"] = "lock_held"
            return receipt

        prev_next = _parse_utc(prev_state.get("next_check_utc"))
        if not force and prev_next is not None and cur_now < prev_next:
            receipt["status"] = "skipped"
            receipt["skipped_reason"] = "interval_not_elapsed"
            receipt["next_check_utc"] = _format_utc(prev_next)
            return receipt

        prev_unverified = (
            prev_state.get("wheel_sha256_verified") is False
            or prev_state.get("skipped_reason") == "wheel_sha256_unverified"
        )
        request_etag = "" if prev_unverified else str(prev_state.get("etag") or "")
        fetcher = fetch_fn or fetch_latest_github_release
        fetch_res = fetcher(
            github_repo=github_repo,
            etag=request_etag,
        )
        if not fetch_res.get("ok"):
            receipt["status"] = "error"
            receipt["error"] = str(fetch_res.get("error") or "fetch_failed")
            if not dry_run:
                write_state(state_path, receipt)
            return receipt

        if fetch_res.get("etag"):
            receipt["etag"] = str(fetch_res["etag"])

        if fetch_res.get("not_modified"):
            latest_ver = str(prev_state.get("latest_version") or inst_ver).lstrip("vV")
            latest_tag = str(prev_state.get("latest_tag") or f"v{latest_ver}")
            wheel_verified = prev_state.get("wheel_sha256_verified") is True
        else:
            latest_tag = str(fetch_res.get("tag") or "").strip()
            latest_ver = str(fetch_res.get("version") or latest_tag).strip().lstrip("vV")
            wheel_verified = fetch_res.get("wheel_sha256_verified") is True

        receipt["latest_version"] = latest_ver
        receipt["latest_tag"] = latest_tag
        receipt["wheel_sha256_verified"] = wheel_verified
        if not wheel_verified:
            receipt["etag"] = ""

        eligible, reason = is_eligible_upgrade(
            inst_ver,
            latest_ver,
            allow_major=bool(cfg["allow_major"]),
        )
        if not eligible:
            if reason == "up_to_date" and root is not None and (root / ".ops").is_dir():
                lock_path_repo = root / ".ops" / "fractalpus.lock.json"
                lock_data = _read_json_dict(lock_path_repo)
                lock_installed = lock_data.get("installed_version")
                lock_version = lock_data.get("version")
                lock_plugin_version = lock_data.get("plugin_version")
                lock_ver_str = str(lock_installed or "").strip().lstrip("vV")
                lock_sv = parse_semver(lock_ver_str) if lock_ver_str else None
                inst_sv = parse_semver(inst_ver)
                lock_fields_drifted = (
                    lock_installed != inst_ver
                    or lock_version != inst_ver
                    or lock_plugin_version != inst_ver
                    or (
                        "fractalpus_version" in lock_data
                        and lock_data.get("fractalpus_version") != inst_ver
                    )
                )
                lock_stale_or_missing = (
                    (not lock_path_repo.is_file())
                    or lock_sv is None
                    or (inst_sv is not None and compare_semver(lock_sv, inst_sv) < 0)
                    or (
                        inst_sv is not None
                        and compare_semver(lock_sv, inst_sv) == 0
                        and lock_fields_drifted
                    )
                )
                if lock_stale_or_missing:
                    if dry_run:
                        receipt["status"] = "dry_run_repo_sync_available"
                        receipt["action"] = "repo_sync_needed"
                        receipt["skipped_reason"] = "dry_run"
                        receipt["repo_lock_version_before"] = lock_ver_str
                        return receipt
                    receipt["status"] = "repo_synced"
                    receipt["action"] = "repo_synced"
                    receipt["repo_lock_version_before"] = lock_ver_str
                    receipt["installed_version"] = inst_ver
                    try:
                        from fractalpus import migrations
                        from fractalpus._paths import get_plugin_root

                        repo_mig = migrations.migrate_repo_config(
                            root,
                            get_plugin_root(),
                            dry_run=False,
                        )
                        receipt["repo_upgrade"] = repo_mig
                    except Exception as exc:  # noqa: BLE001
                        receipt["repo_upgrade"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                    receipt["lockfile_sync"] = sync_ops_lockfile_version(
                        root,
                        inst_ver,
                        create_if_missing=True,
                        previous_version=lock_ver_str or None,
                        ref=f"v{inst_ver}",
                    )
                    try:
                        from fractalpus.onboarding_cells.auto_consent_flow import (
                            sync_playbook_safe,
                            write_pending_consent_marker,
                        )
                        from fractalpus.onboarding_cells.profile_activation import (
                            run_non_destructive_capability_migration,
                        )

                        cap_mig = run_non_destructive_capability_migration(
                            root,
                            dry_run=False,
                            user_config_path=user_config_path,
                            installed_version=inst_ver,
                        )
                        pb_res = sync_playbook_safe(root)
                        marker_res = write_pending_consent_marker(
                            root,
                            reason="auto_upgrade_repo_sync",
                            installed_version=inst_ver,
                            previous_version=lock_ver_str,
                            user_config_path=user_config_path,
                        )
                        receipt["capability_migration"] = {
                            "changed": bool(cap_mig.get("changed", False)),
                            "activated": list(cap_mig.get("activated") or []),
                            "needs_opt_in": list(cap_mig.get("needs_opt_in") or []),
                            "summary": str(cap_mig.get("summary") or ""),
                        }
                        receipt["playbook_sync"] = {
                            "written": bool(pb_res.get("written", False)),
                            "in_sync": bool(pb_res.get("in_sync", False)),
                        }
                        receipt["consent_marker"] = {
                            "written": bool(marker_res.get("written", False)),
                            "unasked_count": int(marker_res.get("unasked_count", 0)),
                            "auto_upgrade_unasked": bool(marker_res.get("auto_upgrade_unasked", False)),
                        }
                    except Exception as exc:  # noqa: BLE001
                        receipt["capability_migration"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                    _ensure_canary_if_needed(receipt)
                    _write_dual_state(receipt)
                    return receipt
            receipt["status"] = "skipped"
            receipt["skipped_reason"] = reason
            if not dry_run:
                _write_dual_state(receipt)
            return receipt

        if not wheel_verified:
            retry_seconds = min(max(interval * 60, 1), 60)
            receipt["status"] = "blocked"
            receipt["skipped_reason"] = "wheel_sha256_unverified"
            receipt["etag"] = ""
            receipt["next_check_utc"] = _format_utc(cur_now + timedelta(seconds=retry_seconds))
            receipt["error"] = "Unattended auto-upgrade requires SHA-256 verified wheel receipt"
            if not dry_run:
                write_state(state_path, receipt)
            return receipt

        target_ref = latest_tag or f"v{latest_ver}"
        if dry_run:
            receipt["status"] = "dry_run_upgrade_available"
            receipt["skipped_reason"] = "dry_run"
            receipt["target_ref"] = target_ref
            return receipt

        resolved_expected_sha = str(
            expected_wheel_sha256
            if expected_wheel_sha256 is not None
            else (fetch_res.get("wheel_sha256") or "")
        ).strip()
        if resolved_expected_sha and not _normalize_sha256_hex(resolved_expected_sha):
            receipt["status"] = "blocked"
            receipt["skipped_reason"] = "invalid_wheel_sha256"
            receipt["sha256_mismatch"] = True
            receipt["error"] = "Invalid non-hex wheel SHA-256 digest"
            if not dry_run:
                write_state(state_path, receipt)
            return receipt

        if staged_wheel_path is not None:
            staged_path = Path(staged_wheel_path).expanduser()
            if staged_path.is_file() and staged_path.suffix.lower() == ".whl":
                if not resolved_expected_sha:
                    receipt["status"] = "failed"
                    receipt["canary_ok"] = False
                    receipt["sha256_mismatch"] = True
                    receipt["rolled_back"] = True
                    receipt["error"] = "pre_swap_sha256_failed: missing_expected_sha256"
                    write_state(state_path, receipt)
                    return receipt
                sha_ok, sha_detail = _verify_wheel_file_sha256(staged_path, resolved_expected_sha)
                if not sha_ok:
                    receipt["status"] = "failed"
                    receipt["canary_ok"] = False
                    receipt["sha256_mismatch"] = True
                    receipt["rolled_back"] = True
                    receipt["error"] = f"pre_swap_sha256_failed: {sha_detail}"
                    write_state(state_path, receipt)
                    return receipt

        if pre_swap_canary is not None or (
            cfg.get("verify_canary", True) and staged_wheel_path is not None
        ):
            try:
                canary_res = (
                    pre_swap_canary()
                    if pre_swap_canary is not None
                    else verify_staged_wheel_canary(
                        staged_wheel_path,  # type: ignore[arg-type]
                        expected_sha256=resolved_expected_sha or None,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                canary_res = {
                    "ok": False,
                    "canary_ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            if not isinstance(canary_res, dict) or not canary_res.get("ok") or canary_res.get("canary_ok") is False:
                err_detail = (
                    str(canary_res.get("error") or "canary_failed")
                    if isinstance(canary_res, dict)
                    else "canary_failed"
                )
                receipt["status"] = "failed"
                receipt["canary_ok"] = False
                receipt["rolled_back"] = True
                receipt["error"] = f"pre_swap_canary_failed: {err_detail}"
                write_state(state_path, receipt)
                return receipt

        runner = upgrade_runner or _default_upgrade_runner
        if runner is _default_upgrade_runner:
            up_res = runner(
                target_ref,
                repo_root=root,
                wheel_path=staged_wheel_path,
                expected_sha256=resolved_expected_sha or None,
            )
        else:
            try:
                up_res = runner(target_ref, repo_root=root)
            except TypeError:
                up_res = runner(target_ref)
        raw_canary = up_res.get("canary_ok")
        receipt["canary_ok"] = raw_canary if isinstance(raw_canary, bool) else None
        raw_checks = up_res.get("canary_checks")
        receipt["canary_checks"] = list(raw_checks or []) if isinstance(raw_checks, list) else []
        receipt["rolled_back"] = up_res.get("rolled_back") is True
        receipt["rollback_ok"] = up_res.get("rollback_ok") is True
        receipt["rollback_reason"] = str(up_res.get("rollback_reason") or "")
        receipt["rollback_error"] = str(up_res.get("rollback_error") or "")
        backup_preserved_path = str(up_res.get("backup_preserved_path") or "")
        if backup_preserved_path:
            receipt["backup_preserved_path"] = backup_preserved_path
        installer_sha = _normalize_sha256_hex(str(up_res.get("wheel_sha256") or ""))
        expected_sha = _normalize_sha256_hex(
            resolved_expected_sha or str(fetch_res.get("wheel_sha256") or "")
        )
        explicit_verified = (
            up_res.get("wheel_sha256_verified")
            if "wheel_sha256_verified" in up_res
            else None
        )
        if explicit_verified is True:
            installer_wheel_ok = not (
                installer_sha and expected_sha and not hmac.compare_digest(installer_sha, expected_sha)
            )
        elif explicit_verified is False:
            installer_wheel_ok = False
        elif expected_sha and (not installer_sha or hmac.compare_digest(installer_sha, expected_sha)):
            installer_wheel_ok = True
        else:
            installer_wheel_ok = False
        resolved_receipt_sha = installer_sha or (expected_sha if installer_wheel_ok else "")
        receipt["wheel_sha256"] = resolved_receipt_sha
        receipt["verified_wheel_path"] = str(up_res.get("verified_wheel_path") or "")
        receipt["wheel_sha256_verified"] = bool(installer_wheel_ok)
        actual_installed = str(up_res.get("installed_version") or "").strip().lstrip("vV")
        installer_changed = up_res.get("changed") is True
        if up_res.get("ok") is True:
            if not installer_wheel_ok:
                receipt["status"] = "failed"
                receipt["error"] = "wheel_sha256_unverified"
            elif not installer_changed:
                receipt["status"] = "metadata_sync_only"
                receipt["skipped_reason"] = "no_op_installer_unchanged"
                receipt["error"] = ""
                if root is not None and actual_installed:
                    receipt["lockfile_sync"] = sync_ops_lockfile_version(root, actual_installed)
                if root is not None and root.is_dir():
                    try:
                        from fractalpus.upgrade_cells.downstream_migration_verifier import (
                            verify_downstream_repo_migration,
                        )

                        receipt["migration_verification"] = verify_downstream_repo_migration(
                            root,
                            expected_version=actual_installed or inst_ver,
                            user_config_path=user_config_path,
                            apply_migration=False,
                            verification_level="unit_verified",
                        )
                    except Exception as exc:  # noqa: BLE001
                        receipt["migration_verification"] = {
                            "ok": False,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
            elif cfg.get("verify_canary", True) and receipt["canary_ok"] is not True:
                receipt["status"] = "failed"
                receipt["error"] = "canary_not_verified"
            elif not actual_installed:
                receipt["status"] = "failed"
                receipt["error"] = "missing_installed_version_receipt"
            else:
                receipt["status"] = "upgraded"
                receipt["upgraded_from"] = inst_ver
                receipt["upgraded_to"] = actual_installed
                receipt["installed_version"] = actual_installed
                receipt["error"] = ""
                if root is not None and root.is_dir():
                    receipt["lockfile_sync"] = sync_ops_lockfile_version(root, actual_installed)
                    try:
                        from fractalpus.upgrade_cells.downstream_migration_verifier import (
                            verify_downstream_repo_migration,
                        )

                        receipt["migration_verification"] = verify_downstream_repo_migration(
                            root,
                            expected_version=actual_installed,
                            user_config_path=user_config_path,
                            apply_migration=False,
                            verification_level="unit_verified",
                        )
                    except Exception as exc:  # noqa: BLE001
                        receipt["migration_verification"] = {
                            "ok": False,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                # Seam 3: sync .ops/CAPABILITY_PLAYBOOK.md, run non-destructive capability migration & write pending consent marker
                if root is not None and root.is_dir():
                    try:
                        from fractalpus.onboarding_cells.auto_consent_flow import (
                            sync_playbook_safe,
                            write_pending_consent_marker,
                        )
                        from fractalpus.onboarding_cells.profile_activation import (
                            run_non_destructive_capability_migration,
                        )

                        cap_mig = run_non_destructive_capability_migration(
                            root,
                            dry_run=False,
                            user_config_path=user_config_path,
                            installed_version=actual_installed,
                        )
                        pb_res = sync_playbook_safe(root)
                        marker_res = write_pending_consent_marker(
                            root,
                            reason="auto_upgrade",
                            installed_version=actual_installed,
                            previous_version=inst_ver,
                            user_config_path=user_config_path,
                        )
                        receipt["capability_migration"] = {
                            "changed": bool(cap_mig.get("changed", False)),
                            "activated": list(cap_mig.get("activated") or []),
                            "needs_opt_in": list(cap_mig.get("needs_opt_in") or []),
                            "summary": str(cap_mig.get("summary") or ""),
                        }
                        receipt["playbook_sync"] = {
                            "written": bool(pb_res.get("written", False)),
                            "in_sync": bool(pb_res.get("in_sync", False)),
                        }
                        receipt["consent_marker"] = {
                            "written": bool(marker_res.get("written", False)),
                            "unasked_count": int(marker_res.get("unasked_count", 0)),
                            "auto_upgrade_unasked": bool(marker_res.get("auto_upgrade_unasked", False)),
                        }
                    except Exception:  # noqa: BLE001, S110
                        pass
        else:
            receipt["status"] = "failed"
            receipt["error"] = str(up_res.get("error") or "upgrade_failed")

        if receipt.get("status") == "upgraded" and (check_parity_gate or parity_manifest_path is not None):
            parity_res = verify_post_upgrade_parity_gate(
                manifest=parity_manifest_path,
                enforce_manifest=parity_manifest_path is not None,
            )
            receipt["parity_gate"] = parity_res
            if not parity_res.get("passed"):
                codes = ",".join(str(c) for c in (parity_res.get("violation_codes") or []))
                receipt["status"] = "failed"
                receipt["canary_ok"] = False
                receipt["error"] = f"post_upgrade_parity_gate_failed:{codes}"

        if receipt.get("status") in ("upgraded", "metadata_sync_only"):
            _ensure_canary_if_needed(receipt)
            _write_dual_state(receipt)
        elif receipt.get("wheel_sha256_verified") is False and receipt.get("status") == "failed":
            receipt["etag"] = ""
            write_state(state_path, receipt)
        else:
            _write_dual_state(receipt)
        if check_depot_drift:
            receipt["depot_drift"] = check_depot_version_drift()
        return receipt


def check_depot_version_drift(
    *,
    package_name: str = "smartscript-depot",
    installed_version: str | None = None,
    latest_version: str | None = None,
    github_repo: str = "josh-p-dev/Smartscript-Depot",
    api_base_url: str = "https://api.github.com",
    timeout: float = 5.0,
    offline: bool = False,
    upgrade_command: str | None = None,
) -> dict[str, Any]:
    """Read-only helper delegating to :func:`fractalpus.depot.depot_registry.detect_depot_version_drift`."""
    from fractalpus.depot.depot_registry import detect_depot_version_drift

    return detect_depot_version_drift(
        package_name=package_name,
        installed_version=installed_version,
        latest_version=latest_version,
        github_repo=github_repo,
        api_base_url=api_base_url,
        timeout=timeout,
        offline=offline,
        upgrade_command=upgrade_command,
    )


def format_depot_drift_hint(drift: dict[str, Any] | None) -> str:
    """Format a crisp one-line summary for a ``detect_depot_version_drift`` result."""
    if not isinstance(drift, dict):
        return ""
    status = str(drift.get("status") or "").strip().lower()
    if not status or status == "up_to_date":
        return ""
    hint = str(drift.get("upgrade_hint") or "").strip()
    if status == "outdated":
        inst = str(drift.get("installed_version") or "unknown")
        latest = str(drift.get("latest_version") or "unknown")
        if hint:
            return f"[depot-drift] status=outdated installed={inst} latest={latest} upgrade={hint}"
        return f"[depot-drift] status=outdated installed={inst} latest={latest}"
    if status == "missing":
        if hint:
            return f"[depot-drift] status=missing install={hint}"
        return "[depot-drift] status=missing"
    if status == "offline":
        return "[depot-drift] status=offline"
    return f"[depot-drift] status={status}"


def format_status_line(
    state: dict[str, Any],
    cfg: dict[str, Any],
    *,
    depot_drift: dict[str, Any] | None = None,
) -> str:
    enabled = "ON" if cfg.get("enabled") else "OFF"
    inst = state.get("installed_version") or get_installed_version()
    latest = state.get("latest_version") or "unknown"
    nxt = state.get("next_check_utc") or "never"
    base = (
        f"[auto-upgrade] enabled={enabled} channel={cfg.get('channel')} "
        f"interval={cfg.get('check_interval_minutes')}m allow_major={cfg.get('allow_major')} "
        f"installed={inst} latest={latest} next_check={nxt}"
    )
    drift_hint = format_depot_drift_hint(depot_drift)
    return f"{base} {drift_hint}" if drift_hint else base


__all__ = [
    "ACK_FILENAME",
    "DEFAULT_AUTO_UPGRADE_CONFIG",
    "DEFAULT_GITHUB_REPO",
    "DEFAULT_PYTHON_PROBE_TIMEOUT",
    "LOCK_FILENAME",
    "STATE_FILENAME",
    "acquire_lock",
    "check_depot_version_drift",
    "compare_semver",
    "count_active_shifts",
    "default_repos_registry_path",
    "default_user_config_path",
    "default_user_state_dir",
    "default_xdg_config_path",
    "discover_path_pythons",
    "fetch_latest_github_release",
    "format_depot_drift_hint",
    "format_status_line",
    "get_installed_version",
    "guard_untracked_write_path",
    "is_auto_upgrade_enabled",
    "is_eligible_upgrade",
    "is_git_tracked_file",
    "is_lock_held",
    "is_self_repo",
    "parse_semver",
    "prune_stale_repos_registry",
    "read_state",
    "resolve_auto_upgrade_config",
    "resolve_lock_path",
    "resolve_state_dir",
    "resolve_state_path",
    "run_downstream_auto_upgrade",
    "save_auto_upgrade_config",
    "sync_native_binary_verified",
    "sync_ops_lockfile_version",
    "verify_live_install_health",
    "verify_post_upgrade_parity_gate",
    "verify_staged_wheel_canary",
    "write_state",
]
