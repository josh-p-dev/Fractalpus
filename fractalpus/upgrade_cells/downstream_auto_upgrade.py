"""Opt-in downstream auto-upgrade policy, ETag release check, and execution engine.

Allows downstream repositories consuming Fractalpus releases to opt into
automatic background upgrades (default ``enabled: false``) with:
- Repo-over-user config resolution (``.ops/fractalpus.json`` > ``~/.fractalpus/config.json``)
- HTTP ``ETag`` caching honoring ``check_interval_minutes``
- Semver major-version guard (``allow_major: false`` by default)
- Cross-process lockfile (``auto_upgrade.lock``) with stale-PID recovery
- Self-repo skip (source checkouts of ``josh-p-dev/Fractalpus`` use ``local_self_upgrade``)
- Delegation to ``fractalpus upgrade --from-github --ref <tag> --json``
- Structured JSON receipt recording canary & rollback status
- Zero edits to tracked repo files (never dirties ``git status``)
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Iterator
import urllib.error
import urllib.request

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

DEFAULT_GITHUB_REPO = "josh-p-dev/Fractalpus"
STATE_FILENAME = "auto_upgrade_state.json"
LOCK_FILENAME = "auto_upgrade.lock"

DEFAULT_AUTO_UPGRADE_CONFIG: dict[str, Any] = {
    "enabled": False,
    "channel": "latest",
    "check_interval_minutes": 15,
    "allow_major": False,
    "verify_canary": True,
    "rollback_on_failure": True,
    "notify_on_upgrade": True,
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


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(str(tmp_path), str(path))
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _normalize_config(raw: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(DEFAULT_AUTO_UPGRADE_CONFIG)
    if "enabled" in raw:
        cfg["enabled"] = bool(raw["enabled"])
    if isinstance(raw.get("channel"), str) and raw["channel"].strip():
        ch = raw["channel"].strip().lower()
        if ch in ("latest", "main"):
            cfg["channel"] = ch
    if "check_interval_minutes" in raw:
        try:
            interval = int(raw["check_interval_minutes"])
            cfg["check_interval_minutes"] = max(1, interval)
        except (TypeError, ValueError):
            pass
    for key in ("allow_major", "verify_canary", "rollback_on_failure", "notify_on_upgrade"):
        if key in raw:
            cfg[key] = bool(raw[key])
    return cfg


def resolve_auto_upgrade_config(
    repo_root: Path | str | None = None,
    *,
    user_config_path: Path | None = None,
) -> dict[str, Any]:
    """Merge default -> user ``~/.fractalpus/config.json`` -> repo ``.ops/fractalpus.json``."""
    merged: dict[str, Any] = dict(DEFAULT_AUTO_UPGRADE_CONFIG)
    u_path = Path(user_config_path) if user_config_path is not None else default_user_config_path()
    user_data = _read_json_dict(u_path)
    if isinstance(user_data.get("auto_upgrade"), dict):
        merged.update(user_data["auto_upgrade"])

    if repo_root is not None:
        r_path = Path(repo_root) / ".ops" / "fractalpus.json"
        repo_data = _read_json_dict(r_path)
        if isinstance(repo_data.get("auto_upgrade"), dict):
            merged.update(repo_data["auto_upgrade"])

    return _normalize_config(merged)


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
    user_config_path: Path | None = None,
) -> dict[str, Any]:
    """Persist ``auto_upgrade`` settings to repo ``.ops/fractalpus.json`` or user config."""
    if is_global:
        target = Path(user_config_path) if user_config_path is not None else default_user_config_path()
    else:
        root = Path(repo_root).expanduser().resolve() if repo_root is not None else Path.cwd().resolve()
        target = root / ".ops" / "fractalpus.json"

    data = _read_json_dict(target)
    section = dict(DEFAULT_AUTO_UPGRADE_CONFIG)
    if isinstance(data.get("auto_upgrade"), dict):
        section.update(data["auto_upgrade"])
    section["enabled"] = bool(enabled)
    if interval_minutes is not None:
        section["check_interval_minutes"] = max(1, int(interval_minutes))
    if allow_major is not None:
        section["allow_major"] = bool(allow_major)
    if channel is not None and channel.strip().lower() in ("latest", "main"):
        section["channel"] = channel.strip().lower()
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
    try:
        import fractalpus

        ver = str(getattr(fractalpus, "__version__", "") or "").strip()
        if ver:
            return ver
    except Exception:
        pass
    try:
        import importlib.metadata

        return importlib.metadata.version("fractalpus")
    except Exception:
        return "0.0.0"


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


def fetch_latest_github_release(
    *,
    github_repo: str = DEFAULT_GITHUB_REPO,
    etag: str = "",
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Query GitHub latest release API using HTTP ``ETag`` to avoid rate limits."""
    url = f"https://api.github.com/repos/{github_repo}/releases/latest"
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
            return {
                "ok": bool(tag),
                "status": status,
                "not_modified": False,
                "tag": tag,
                "version": version,
                "etag": new_etag,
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
                "error": "",
            }
        return {
            "ok": False,
            "status": int(exc.code),
            "not_modified": False,
            "tag": "",
            "version": "",
            "etag": etag,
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
            "error": f"{type(exc).__name__}: {exc}",
        }


def _default_upgrade_runner(target_ref: str, *, timeout: float = 150.0) -> dict[str, Any]:
    cmd = [
        sys.executable,
        "-m",
        "fractalpus",
        "upgrade",
        "--from-github",
        "--ref",
        target_ref,
        "--json",
    ]
    kwargs = windows_silent_subprocess_kwargs()
    try:
        proc = subprocess.run(
            cmd,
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
            "canary_ok": False,
            "rolled_back": False,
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
    ok = proc.returncode == 0 and bool(parsed.get("ok", True))
    canary_ok = bool(parsed.get("canary_ok", ok))
    rolled_back = bool(parsed.get("rolled_back", False))
    err = str(parsed.get("error") or "") if not ok else ""
    if not ok and not err:
        err = (proc.stderr or f"exit_{proc.returncode}").strip()[:500]
    return {
        "ok": ok,
        "returncode": int(proc.returncode),
        "canary_ok": canary_ok,
        "rolled_back": rolled_back,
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


def run_downstream_auto_upgrade(
    repo_root: Path | str | None = None,
    *,
    force: bool = False,
    dry_run: bool = False,
    quiet: bool = False,
    user_config_path: Path | None = None,
    state_dir: Path | None = None,
    github_repo: str = DEFAULT_GITHUB_REPO,
    installed_version: str | None = None,
    fetch_fn: Callable[..., dict[str, Any]] | None = None,
    upgrade_runner: Callable[..., dict[str, Any]] | None = None,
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

    if is_self_repo(root):
        receipt["status"] = "skipped"
        receipt["skipped_reason"] = "self_repo"
        return receipt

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

        fetcher = fetch_fn or fetch_latest_github_release
        fetch_res = fetcher(
            github_repo=github_repo,
            etag=str(prev_state.get("etag") or ""),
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
        else:
            latest_tag = str(fetch_res.get("tag") or "").strip()
            latest_ver = str(fetch_res.get("version") or latest_tag).strip().lstrip("vV")

        receipt["latest_version"] = latest_ver
        receipt["latest_tag"] = latest_tag

        eligible, reason = is_eligible_upgrade(
            inst_ver,
            latest_ver,
            allow_major=bool(cfg["allow_major"]),
        )
        if not eligible:
            receipt["status"] = "skipped"
            receipt["skipped_reason"] = reason
            if not dry_run:
                write_state(state_path, receipt)
            return receipt

        target_ref = latest_tag or f"v{latest_ver}"
        if dry_run:
            receipt["status"] = "dry_run_upgrade_available"
            receipt["skipped_reason"] = "dry_run"
            receipt["target_ref"] = target_ref
            return receipt

        runner = upgrade_runner or _default_upgrade_runner
        up_res = runner(target_ref)
        receipt["canary_ok"] = bool(up_res.get("canary_ok", False))
        receipt["rolled_back"] = bool(up_res.get("rolled_back", False))
        if up_res.get("ok"):
            receipt["status"] = "upgraded"
            receipt["upgraded_from"] = inst_ver
            receipt["upgraded_to"] = latest_ver
            receipt["installed_version"] = latest_ver
            receipt["error"] = ""
        else:
            receipt["status"] = "failed"
            receipt["upgraded_from"] = inst_ver
            receipt["upgraded_to"] = latest_ver
            receipt["error"] = str(up_res.get("error") or "upgrade_failed")

        write_state(state_path, receipt)
        return receipt


def format_status_line(state: dict[str, Any], cfg: dict[str, Any]) -> str:
    enabled = "ON" if cfg.get("enabled") else "OFF"
    inst = state.get("installed_version") or get_installed_version()
    latest = state.get("latest_version") or "unknown"
    nxt = state.get("next_check_utc") or "never"
    return (
        f"[auto-upgrade] enabled={enabled} channel={cfg.get('channel')} "
        f"interval={cfg.get('check_interval_minutes')}m allow_major={cfg.get('allow_major')} "
        f"installed={inst} latest={latest} next_check={nxt}"
    )


__all__ = [
    "DEFAULT_AUTO_UPGRADE_CONFIG",
    "DEFAULT_GITHUB_REPO",
    "LOCK_FILENAME",
    "STATE_FILENAME",
    "acquire_lock",
    "compare_semver",
    "default_user_config_path",
    "default_user_state_dir",
    "fetch_latest_github_release",
    "format_status_line",
    "get_installed_version",
    "is_auto_upgrade_enabled",
    "is_eligible_upgrade",
    "is_lock_held",
    "is_self_repo",
    "parse_semver",
    "read_state",
    "resolve_auto_upgrade_config",
    "resolve_lock_path",
    "resolve_state_dir",
    "resolve_state_path",
    "run_downstream_auto_upgrade",
    "save_auto_upgrade_config",
    "write_state",
]
